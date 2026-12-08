"""자체 점검. 돈이 걸린 부분만 본다 — 슬리브 회계, 가드레일, 킬스위치, 판단 검증, 정책 경계.

    python -m ai_trader.selfcheck
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

from . import autoresearch, backtest, brain, broker as bk, config as C, data, journal, loop


def check(name: str, fn) -> bool:
    try:
        fn()
    except AssertionError as exc:
        print(f"  FAIL  {name}: {exc}")
        return False
    except Exception as exc:
        print(f"  ERROR {name}: {type(exc).__name__}: {exc}")
        return False
    print(f"  ok    {name}")
    return True


def sleeves_are_separate():
    b = bk.PaperBroker.fresh(10_000_000)
    assert b.cash["STABLE"] == 6_000_000, b.cash
    assert b.cash["AGGRESSIVE"] == 4_000_000, b.cash
    b.buy("005930", "STABLE", 10, 70_000)
    assert b.cash["AGGRESSIVE"] == 4_000_000, "공격 슬리브 현금이 안정 매수에 쓰였다"
    b.sell("005930", 10, 80_000)
    assert b.cash["AGGRESSIVE"] == 4_000_000, "매도 대금이 다른 슬리브로 샜다"
    assert b.realized["STABLE"] > 0 and b.realized["AGGRESSIVE"] == 0


def position_cap_holds():
    b = bk.PaperBroker.fresh(10_000_000)
    try:
        b.buy("005930", "STABLE", 60, 70_000)  # 420만 = STABLE 의 70%
    except bk.Rejected:
        return
    raise AssertionError("20% 상한을 넘는 매수가 통과했다")


def cannot_spend_more_than_sleeve_cash():
    b = bk.PaperBroker.fresh(10_000_000)
    try:
        b.buy("005930", "AGGRESSIVE", 100, 70_000)  # 700만 > 공격 400만
    except bk.Rejected:
        return
    raise AssertionError("슬리브 현금을 초과한 매수가 통과했다")


def market_cap_is_half_each():
    assert C.MARKET_WEIGHTS == {"KR": 0.5, "US": 0.5}
    b = bk.PaperBroker.fresh(10_000_000)
    old = C.MARKET_WEIGHTS["US"]
    C.MARKET_WEIGHTS["US"] = 0.01
    try:
        try:
            b.buy("AAPL", "AGGRESSIVE", 1, 100)
        except bk.Rejected as exc:
            assert "market cap" in str(exc), exc
        else:
            raise AssertionError("해외 시장 자본 상한을 넘긴 주문이 통과했다")
    finally:
        C.MARKET_WEIGHTS["US"] = old
    snap = b.snapshot({})
    assert snap["market_allocation"]["KR"]["max_weight"] == 0.5


def buy_sell_rebuy_is_free():
    b = bk.PaperBroker.fresh(10_000_000)
    b.buy("005930", "STABLE", 10, 70_000)
    b.sell("005930", 10, 71_000)
    assert "005930" not in b.positions
    b.buy("005930", "AGGRESSIVE", 5, 69_000)  # 판 종목을 다른 슬리브로 재매수
    assert b.positions["005930"].sleeve == "AGGRESSIVE"
    b.sell("005930", 2, 72_000)               # 부분 매도
    assert b.positions["005930"].qty == 3


def fractional_shares_survive_the_round_trip():
    """$3.71 로 NVDA 한 주는 못 산다. 0.017주는 살 수 있어야 한다.

    국내는 반대다 — KRX 에 소수점 주식이 없으므로 0.5주 주문은 0주로 잘려야 한다.
    """
    assert bk.round_qty("NVDA", 0.1131549) == 0.113154, "해외 수량이 6자리에서 안 잘린다"
    assert bk.round_qty("NVDA", "0.123456") == 0.123456, "정확한 6자리가 float 오차로 줄었다"
    assert bk.round_qty("NVDA", "not-a-number") == 0, "잘못된 수량이 주문 후보로 남았다"
    assert bk.round_qty("NVDA", float("nan")) == 0, "NaN 수량이 주문 후보로 남았다"
    assert bk.round_qty("005930", 3.9) == 3.0, "국내에 소수점 주식이 생겼다"
    assert bk.round_qty("NVDA", 0) == 0 and bk.round_qty("NVDA", -5) == 0

    b = bk.PaperBroker.fresh(1_000_000)
    b.buy("NVDA", "AGGRESSIVE", 0.017, 212.04)
    assert b.positions["NVDA"].qty == 0.017, "소수점 매수가 장부에 안 남았다"

    b.sell("NVDA", 0.007, 213.0)
    assert abs(b.positions["NVDA"].qty - 0.01) < bk.QTY_EPSILON, "부분 매도 후 수량이 틀렸다"
    b.sell("NVDA", 0.01, 213.0)
    assert "NVDA" not in b.positions, "전량 매도인데 먼지가 남아 재매수가 막힌다"

    # 국내는 한 주 미만이면 아예 주문이 안 나가야 한다 (0 으로 잘리므로 거절)
    try:
        b.buy("005930", "STABLE", 0.5, 70_000)
        raise AssertionError("국내에서 0.5주가 체결됐다")
    except bk.Rejected:
        pass


def fractional_buy_goes_out_as_amount():
    """토스는 소수점 매수를 quantity 로 안 받는다. 금액(orderAmount)으로 바꿔 보내야 한다.

    quantity 로 보내면 400 invalid-request 다 — 주문이 나간 줄 알고 장부에만 적히는 게
    제일 위험하다.
    """
    body = bk.TossVenue.order_body("NVDA", "BUY", 0.017, 212.04)
    assert body["orderType"] == "MARKET", "소수점 매수가 지정가로 나간다"
    assert "quantity" not in body, "소수점 매수에 quantity 를 실었다 — 400 난다"
    assert body["orderAmount"] == "3.60", f"금액이 틀렸다: {body}"

    sell = bk.TossVenue.order_body("NVDA", "SELL", 0.113154, 212.04)
    assert sell["orderType"] == "MARKET" and sell["quantity"] == "0.113154"
    assert "orderAmount" not in sell, "매도에 금액을 실었다"

    whole = bk.TossVenue.order_body("NVDA", "BUY", 3.0, 212.04)
    assert whole["orderType"] == "LIMIT" and whole["quantity"] == "3", "정수 주문까지 시장가로 나간다"
    assert whole["price"] == "212.04", "토스 decimal 필드가 문자열이 아니다"
    assert bk.TossVenue.order_body("PENNY", "BUY", 1, 0.12349)["price"] == "0.1234"

    # 소수점 6자리를 넘기면 토스가 400 을 준다. round_qty 가 그 전에 잘라야 한다.
    assert len(bk.TossVenue.order_body("NVDA", "SELL",
                                       bk.round_qty("NVDA", 0.1234567), 1)["quantity"]
               .split(".")[1]) == 6
    # 반올림하면 보유보다 0.000001주 많이 팔려다 매도가능수량 부족으로 거부된다
    assert bk.TossVenue.order_body("NVDA", "SELL", 0.1234567, 1)["quantity"] == "0.123456", \
        "소수점 매도 수량을 반올림했다 — 가진 것보다 많이 판다"


def kill_switch_halts_trading():
    b = bk.PaperBroker.fresh(10_000_000)
    b.buy("005930", "STABLE", 15, 70_000)
    crash = {"005930": 70_000 * 0.1}
    assert b.check_kill_switch(crash), "폭락에도 킬스위치가 안 걸렸다"
    try:
        b.buy("000660", "STABLE", 1, 1_000)
    except bk.Rejected:
        return
    raise AssertionError("정지된 랩이 계속 매수했다")


def validate_rejects_impossible_orders():
    b = bk.PaperBroker.fresh(10_000_000)
    snap = b.snapshot({})
    prices = {"005930": 70_000, "000660": 150_000}
    out = brain.validate([
        {"symbol": "005930", "action": "BUY", "sleeve": "STABLE", "quantity": 5, "confidence": 1, "reason": ""},
        {"symbol": "000660", "action": "SELL", "sleeve": "STABLE", "quantity": 5, "confidence": 1, "reason": ""},
        {"symbol": "999999", "action": "BUY", "sleeve": "STABLE", "quantity": 5, "confidence": 1, "reason": ""},
        {"symbol": "005930", "action": "BUY", "sleeve": "STABLE", "quantity": 3, "confidence": 1, "reason": ""},
        {"symbol": "035420", "action": "HOLD", "sleeve": "STABLE", "quantity": 0, "confidence": 1, "reason": ""},
    ], snap, prices)
    syms = [d["symbol"] for d in out]
    assert syms == ["005930"], f"검증이 이상한 주문을 통과시켰다: {syms}"


def observations_carry_no_signal():
    feed = data.SyntheticFeed()
    pack = data.observe(feed, C.UNIVERSE[:2], with_news=False)
    assert len(pack) == 2 and pack[0]["closes_60d"], "관측 팩이 비었다"
    keys = set(pack[0]["observed"])
    banned = {"signal", "action", "buy", "sell", "score", "recommendation"}
    assert not (keys & banned), f"관측 팩에 판단이 섞였다: {keys & banned}"


def score_punishes_volatility():
    calm = [100, 101, 102, 103, 104, 105]
    wild = [100, 130, 80, 120, 90, 105]  # 같은 끝값, 훨씬 큰 흔들림
    assert backtest.score(calm)["risk_adjusted"] > backtest.score(wild)["risk_adjusted"]
    assert backtest.score(wild)["max_drawdown_pct"] > backtest.score(calm)["max_drawdown_pct"]


def policy_guardrails_are_protected():
    current = C.POLICY.read_text(encoding="utf-8")
    assert autoresearch.GUARD_HEADING in current, "policy.md 에 경계 섹션이 없다"
    assert autoresearch._guard_intact(current + "\n\n새 문장\n", current)
    tampered = current.replace("20%", "90%")
    assert not autoresearch._guard_intact(tampered, current), "경계 훼손을 못 잡았다"


def backtest_runs_headless():
    result = backtest.run(days=3, quiet=True)
    assert result["days"] >= 1, result
    assert "risk_adjusted" in result and "equity_curve" in result
    assert set(result["final"]["sleeves"]) == {"STABLE", "AGGRESSIVE"}


def state_survives_a_restart():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        b = bk.PaperBroker.fresh(10_000_000)
        b.buy("005930", "AGGRESSIVE", 5, 70_000)
        b.save(path)
        again = bk.PaperBroker.load(path)
        assert again.positions["005930"].qty == 5
        assert again.cash == b.cash


def stub_records_never_feed_learning():
    stub = {"brain": "offline-stub", "symbol": "005930", "action": "BUY", "price": 70_000}
    real = {"brain": "claude-opus-5", "symbol": "000660", "action": "BUY", "price": 150_000}
    assert autoresearch._real([stub, real]) == [real], "스텁 기록이 정책 개선 근거로 샜다"
    before = len(journal.read("decisions"))
    journal.jot("decisions", stub)
    try:
        syms = [h["symbol"] for h in loop.recent_history(data.SyntheticFeed())]
        assert "005930" not in syms or before, "스텁 판단이 AI 의 과거 기록으로 들어갔다"
    finally:
        path = C.RESEARCH / "decisions.jsonl"
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join(lines[:-1]) + ("\n" if lines[:-1] else ""), encoding="utf-8")


def stop_loss_is_a_boundary_not_a_suggestion():
    """-15% 는 사람이 정한 경계다. brain 이 버티기로 해도 넘길 수 없어야 한다."""
    assert C.STOP_LOSS_PCT == -15.0, f"손절선이 -15% 가 아니다: {C.STOP_LOSS_PCT}"
    b = bk.PaperBroker.fresh(10_000_000)
    b.buy("005930", "STABLE", 10, 100_000)
    assert not b.stop_loss_breaches({"005930": 90_000}), "-10% 인데 손절이 걸렸다"
    hits = b.stop_loss_breaches({"005930": 85_000})          # 정확히 -15%
    assert len(hits) == 1 and hits[0]["qty"] == 10, f"-15% 에서 안 걸렸다: {hits}"
    assert b.stop_loss_breaches({"005930": 50_000}), "-50% 인데 손절이 안 걸렸다"
    # 가격을 모르면 손실도 모른다 — 모른 채로 팔지 않는다
    assert not b.stop_loss_breaches({}), "가격 없이 손절을 집행했다"
    assert not b.stop_loss_breaches({"005930": 0}), "가격 0 으로 손절을 집행했다"

    # 루프가 실제로 정리하는지 (brain 호출 없이).
    # enforce_stop_loss 는 저널에 쓴다 — 테스트가 진짜 거래 기록을 오염시키면 안 되므로 되돌린다.
    before = {s: len(journal.read(s)) for s in ("decisions", "incidents")}
    try:
        out = loop.enforce_stop_loss(b, {"005930": 85_000})
        assert out and out[0]["status"] == "FILLED", f"손절 매도가 안 나갔다: {out}"
        assert "005930" not in b.positions, "손절했는데 보유가 남았다"
        assert out[0]["brain"] == "guardrail", "손절이 AI 판단으로 기록됐다"
    finally:
        for stream, kept in before.items():
            path = C.RESEARCH / f"{stream}.jsonl"
            if path.exists():
                lines = path.read_text(encoding="utf-8").splitlines()[:kept]
                path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def buy_sell_hold_are_all_reachable():
    """세 가지가 전부 가능해야 한다. HOLD 는 '주문 없음'으로 나타난다."""
    b = bk.PaperBroker.fresh(10_000_000)
    snap = b.snapshot({})
    prices = {"005930": 70_000, "000660": 150_000}
    base = {"sleeve": "STABLE", "confidence": 1, "reason": ""}

    buys = brain.validate([{"symbol": "005930", "action": "BUY", "quantity": 5, **base}], snap, prices)
    assert [d["action"] for d in buys] == ["BUY"], "BUY 가 막혔다"
    b.buy("005930", "STABLE", 5, 70_000)

    snap = b.snapshot(prices)
    sells = brain.validate([{"symbol": "005930", "action": "SELL", "quantity": 5, **base}], snap, prices)
    assert [d["action"] for d in sells] == ["SELL"], "SELL 이 막혔다"

    holds = brain.validate([{"symbol": "005930", "action": "HOLD", "quantity": 0, **base}], snap, prices)
    assert holds == [], "HOLD 가 주문으로 바뀌었다 — 보유는 아무것도 하지 않는 것이다"
    assert brain.validate([], snap, prices) == [], "무거래 사이클이 불가능하다"
    assert b.positions["005930"].qty == 5, "HOLD 인데 보유가 바뀌었다"

    b.sell("005930", 5, 71_000)
    b.buy("005930", "AGGRESSIVE", 3, 69_000)   # 판 종목을 다른 슬리브로 재매수
    assert b.positions["005930"].sleeve == "AGGRESSIVE", "재매수가 막혔다"


def benchmark_refuses_to_invent_alpha():
    """지수가 없으면 초과수익을 0 으로 채우지 않는다. 없으면 없다고 말해야 한다."""
    from . import benchmark
    flat = benchmark.alpha([100.0, 110.0], symbol="^NOSUCHINDEX")
    assert flat.get("unavailable"), f"없는 지수로 초과수익을 만들었다: {flat}"
    got = benchmark.alpha([100.0] * 30)
    if got.get("unavailable"):
        return  # 아직 지수를 안 받았다 — 그렇다고 말하는 것이 맞다
    assert got["benchmark"] == C.BENCHMARK == "^GSPC"
    assert got["alpha_pct"] == round(
        got["strategy_return_pct"] - got["benchmark_return_pct"], 3), "alpha 계산이 안 맞는다"
    assert got["beat_benchmark"] == (
        got["strategy_return_pct"] > got["benchmark_return_pct"]), "승패 판정이 뒤집혔다"


def ported_indicators_still_compute_correctly():
    """invest/signals.py 를 옮겨오면서 계산이 깨지지 않았는지. 검증값은 원본 테스트에서 가져왔다."""
    from . import indicators as I
    assert I.rsi(list(range(1, 30))) == 100.0, "단조 상승 RSI 가 100 이 아니다"
    assert I.rsi(list(range(30, 1, -1))) == 0.0, "단조 하락 RSI 가 0 이 아니다"
    assert I.rsi([1, 2, 3]) is None, "데이터가 모자라면 None 이어야 한다"
    assert I.ma_alignment([100 + i for i in range(60)])["alignment"] == "정배열"
    assert I.ma_alignment([100 - i for i in range(60)])["alignment"] == "역배열"
    # 가격대가 달라도 비교 가능해야 한다 (삼성전자 1314 와 NVDA -0.5 를 그대로 비교하면 오판)
    cheap = I.macd([1 * 1.01 ** i for i in range(60)])
    rich = I.macd([1000 * 1.01 ** i for i in range(60)])
    assert abs(cheap["histogram_pct"] - rich["histogram_pct"]) < 1e-9, "가격 정규화가 깨졌다"
    bars = [{"date": f"d{i}", "open": 100, "high": 101, "low": 99, "close": 100, "volume": 1000}
            for i in range(60)]
    assert I.adx(bars)["strength"] == "없음", "평평한 구간에서 추세가 있다고 한다"


def quant_measures_but_never_decides():
    """퀀트 점수는 관측이다. 주문으로 번역하는 순간 판단 주체가 둘이 된다."""
    from . import indicators as I, quant as Q
    assert not hasattr(Q, "position_size_pct"), "비중 결정 함수가 따라 들어왔다"
    bars = [{"date": f"d{i:03d}", "open": 100 * 1.01 ** i, "high": 101 * 1.01 ** i,
             "low": 99 * 1.01 ** i, "close": 100 * 1.01 ** i, "volume": 1000.0 + i}
            for i in range(80)]
    m = Q.measure(I.analyze(bars))
    assert set(m) == {"score", "parts", "reasons", "mode"}, f"측정 외의 것이 섞였다: {sorted(m)}"
    assert set(m["parts"]) == set(Q.COMPONENTS), "구성요소가 빠졌다"
    assert 0 <= m["score"] <= 100 and len(m["reasons"]) == 5

    # 관측 팩 어디에도 '무엇을 해라'가 없어야 한다. macd 의 signal 은 지표 선 이름이라 예외.
    banned = {"verdict", "buy", "sell", "action", "recommendation", "order"}
    pack = data.observe(data.SyntheticFeed(), C.UNIVERSE[:2], with_news=False)

    def keys(node):
        if isinstance(node, dict):
            for k, v in node.items():
                yield k
                yield from keys(v)
        elif isinstance(node, list):
            for v in node:
                yield from keys(v)

    found = banned & set(keys(pack))
    assert not found, f"관측 팩에 판단이 섞였다: {found}"
    assert pack[0]["quant"]["score"] >= 0, "퀀트 점수가 팩에 안 실렸다"
    assert pack[0]["indicators"]["adx"], "ADX 가 안 실렸다 — OHLC 가 안 넘어온다"


def kr_orders_snap_to_tick_before_sending():
    """국내 지정가는 호가단위에 맞아야 토스가 받는다. 틀린 가격은 보내기 전에 내림한다."""
    for price, want in ((1_999, 1_999), (2_003, 2_000), (4_999, 4_995), (19_995, 19_990),
                        (49_990, 49_950), (70_050, 70_000), (199_900, 199_900),
                        (499_700, 499_500), (501_500, 501_000)):
        assert bk.snap_price(price) == want, f"{price} → {bk.snap_price(price)} (기대 {want})"
    try:
        bk.make_broker(paper=False)
    except RuntimeError as exc:
        assert "쓸 수 있는 증권사가 없다" in str(exc), f"엉뚱한 이유로 막혔다: {exc}"
        return  # 키가 하나도 없으면 여기서 막히는 게 맞다
    assert C.have_broker_keys(), "키도 없이 실계좌 브로커가 만들어졌다"


def telegram_commands_cannot_place_orders():
    """텔레그램으로 받을 수 있는 것은 조회와 '멈추기'뿐이다.

    봇 토큰은 언제든 샐 수 있다. 매수·매도 명령을 받게 만들면 그 토큰이 계좌를 여는
    열쇠가 된다. 켜는 명령도 없다 — 멈추는 것은 안전한 방향이지만 켜는 것은 아니다.
    그리고 발신자가 내가 아니면 아무 일도 일어나지 않아야 한다.
    """
    from . import telegramctl as TC

    allowed = {"/status", "/positions", "/orders", "/stop", "/help", "/start"}
    assert set(TC.COMMANDS) == allowed, f"명령이 늘었다: {set(TC.COMMANDS) ^ allowed}"

    # '/' 를 쳤을 때 뜨는 목록과 실제로 먹는 명령이 어긋나면 안 된다.
    # 메뉴에 있는데 안 먹으면 거짓말이고, 먹는데 메뉴에 없으면 외워야 한다.
    menu = {"/" + name for name in TC.COMMAND_HELP}
    assert menu <= allowed, f"메뉴에 없는 명령이 있다: {menu - allowed}"
    assert allowed - menu == {"/start"}, f"메뉴에서 빠진 명령: {allowed - menu - {'/start'}}"
    for word in ("/buy", "/sell", "/order", "/live", "/flat"):
        assert TC.handle(word) is None, f"{word} 에 반응한다"

    src = Path(TC.__file__).read_text(encoding="utf-8")
    body = src.split('"""', 2)[2]          # 모듈 독스트링은 빼고 코드만 본다
    for banned in (".buy(", ".sell(", ".order(", "make_broker", "AI_TRADER_LIVE",
                   "engine.start", "E.start"):
        assert banned not in body, f"명령 모듈이 주문/실행을 건드린다: {banned}"
    # 켜는 것은 화면에서만 한다. stop 은 있고 start 는 없어야 한다.
    assert "E.stop()" in body and "def cmd_stop" in body, "정지 명령이 사라졌다"

    # 발신자 확인이 살아 있어야 한다 — 이게 빠지면 아무나 /stop 을 누를 수 있다.
    assert "C.TELEGRAM_CHAT_ID" in body and "continue" in body, "발신자 확인이 없다"


def ledger_survives_a_crash_mid_cycle():
    """체결은 났는데 장부에 안 남는 구간이 없어야 한다.

    사이클 끝에 한 번만 저장하면 체결과 저장 사이에 관측(20초)·판단(25초)·다음 주문이
    다 들어간다. 그 1분 사이에 프로세스가 죽으면 증권사에는 체결이 남고 우리 장부에는
    안 남는다 — 이미 쓴 현금을 남아 있다고 여기게 되고, 그 다음부터 20% 상한도
    손절 -15% 도 전부 허구 위에서 계산된다.

    저장 자체도 원자적이어야 한다. 덮어쓰다 죽어서 JSON 이 잘리면 다음 실행의 load()
    가 거기서 터지고, 장부가 통째로 사라진다.
    """
    src = (Path(__file__).parent / "loop.py").read_text(encoding="utf-8")
    body = src.split("def cycle(", 1)[1].split("\ndef ", 1)[0]
    orders_block = body.split("for d in orders:", 1)[1]
    assert "broker.save()" in orders_block.split("prices = feed.prices", 1)[0], \
        "주문 루프 안에서 장부를 저장하지 않는다 — 체결과 저장 사이에 크래시 창이 열린다"
    stop_block = src.split("def enforce_stop_loss(", 1)[1].split("\ndef ", 1)[0]
    assert "broker.save()" in stop_block, "손절 체결 뒤 장부를 저장하지 않는다"

    # 저장은 원자적이어야 한다 — 반쪽 파일이 남으면 load() 가 터진다.
    bsrc = (Path(__file__).parent / "broker.py").read_text(encoding="utf-8")
    save_block = bsrc.split("def save(", 1)[1].split("\n    # ---------- 조회", 1)[0]
    assert "os.replace" in save_block, "장부를 제자리에서 덮어쓴다 — 쓰다 죽으면 잘린다"

    # 실제로 저장하고 다시 읽었을 때 보유·현금·실현손익이 그대로 돌아와야 한다.
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "state.json"
        b = bk.PaperBroker.fresh(1_000_000)
        b.buy("005930", "STABLE", 1, 70_000)      # 20% 상한 안에 들어가는 수량
        b.save(path)
        assert not list(Path(tmp).glob("*.tmp")), "임시 파일이 남았다"
        back = bk.PaperBroker.load(path)
        assert back.positions["005930"].qty == 1, back.positions
        assert round(back.cash["STABLE"]) == round(b.cash["STABLE"]), (back.cash, b.cash)
        assert back.realized == b.realized


def telegram_notifies_but_never_orders():
    """알림은 관찰 장치다 — 랩의 일부가 아니다.

    두 가지를 못 하게 막아 둔다.
      1) 텔레그램이 죽거나 꺼져 있어도 기록은 그대로 남아야 한다. 알림이 기록을
         막으면 랩의 유일한 증인이 사라진다.
      2) 텔레그램 경로로 주문이 나가면 안 된다. 봇 토큰이 새는 순간 그게 계좌를
         여는 문이 된다. 무엇을 사고 팔지는 brain 이, 실주문 여부는 .env 가 정한다.
    """
    from . import telegram as T

    src = Path(T.__file__).read_text(encoding="utf-8")
    body = src.split('"""', 2)[2]          # 모듈 독스트링은 빼고 코드만 본다
    # 주문번호를 '표시'하는 것과 주문을 '내는' 것은 다르다 — 후자만 막는다.
    for banned in ("import broker", "from .broker",
                   ".buy(", ".sell(", ".order(", ".send(symbol", "AI_TRADER_LIVE"):
        assert banned not in body, f"알림 모듈이 주문을 낼 수 있다: {banned}"

    # 꺼져 있으면 조용히 아무 일도 안 한다 — 예외를 올리지 않는다.
    assert T.enabled() is False or C.TELEGRAM_TOKEN, "토큰 없이 켜졌다고 한다"
    T.on_record("decisions", {"status": "FILLED", "symbol": "005930", "quantity": 1})
    T.on_record("incidents", {"kind": "kill_switch"})

    # 알림이 터져도 기록은 남는다.
    sent = []
    original_enabled, original_send = T.enabled, T.send
    T.enabled = lambda: True
    T.send = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("텔레그램 죽음"))
    original_research = C.RESEARCH
    try:
        with tempfile.TemporaryDirectory() as tmp:
            C.RESEARCH = Path(tmp)
            rec = journal.jot("decisions", {"symbol": "005930", "status": "FILLED"})
            assert rec["symbol"] == "005930", rec
            written = (Path(tmp) / "decisions.jsonl").read_text(encoding="utf-8")
            assert "005930" in written, "알림이 터지자 기록이 사라졌다"
    finally:
        C.RESEARCH, T.enabled, T.send = original_research, original_enabled, original_send

    # 평범한 기록까지 다 보내면 알림이 배경소음이 된다 — 보낼 것만 보낸다.
    assert T._decision_text({"status": "HOLD"}) is None, "체결도 아닌 것을 알린다"
    assert "market_closed" not in T.INCIDENT_KINDS, "매일 나오는 장 마감을 알린다"
    assert sent == []


def every_trade_is_fully_recorded():
    """한 번의 매매가 남기는 기록에 구멍이 없어야 한다.

    한때 증권사 응답(fill['broker'])을 통째로 버렸다. 그러면 주문번호가 사라지고,
    우리 장부 한 줄과 증권사 원장 한 줄을 맞춰 볼 방법이 영원히 없어진다 —
    "주문이 진짜 나갔나"에 답할 수 없게 된다.

    요청 수량도 체결 수량과 다를 수 있다. 브로커는 시장 단위에 맞춰 잘라내고,
    전량 매도는 보유량까지만 나간다. 요청만 적으면 장부 차이를 설명할 수 없다.
    """
    kr = loop._filled({"side": "BUY", "qty": 7, "price": 70_000, "cost": 490_073,
                       "broker": {"ord_no": "0001234", "venue": "토스증권(국내)",
                                  "return_code": 0}}, "005930")
    for field in ("status", "filled_qty", "fill_price", "amount", "order_no", "venue"):
        assert kr.get(field) is not None, f"체결 기록에 {field} 가 없다: {kr}"
    assert kr["order_no"] == "0001234", "증권사 주문번호를 버렸다"
    assert kr["filled_qty"] == 7 and kr["amount"] == 490_073, kr
    assert kr["broker_response"], "증권사 원본 응답을 안 남겼다"
    assert "usd_krw" not in kr, "국내 거래에 환산율을 적었다"

    us = loop._filled({"side": "SELL", "qty": 0.5, "price": 190.0, "proceeds": 127_800,
                       "realized_pnl": -3_200, "broker": {"venue": "토스증권"}}, "AAPL")
    assert us["usd_krw"] == C.USD_KRW, "해외 거래인데 환산율을 안 적었다"
    assert us["amount"] == 127_800 and us["realized_pnl"] == -3_200, us

    # 체결 경로가 _filled 를 실제로 쓰는가 — 옛날처럼 realized_pnl 만 적으면 안 된다.
    src = (Path(__file__).parent / "loop.py").read_text(encoding="utf-8")
    assert src.count("_filled(") >= 3, "체결 기록 경로가 _filled 를 안 쓰는 데가 있다"
    assert 'status="FILLED"' not in src, "FILLED 를 _filled 밖에서 직접 적는 곳이 남아 있다"


def env_file_actually_reaches_config():
    """.env 에 키를 넣으면 실제로 읽혀야 한다. 안 읽으면 키를 넣어도 아무 일이 안 일어난다."""
    import os
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / ".env"
        p.write_text('# 주석\n\nAI_TRADER_ENVTEST=  값  \nBAD_LINE\n'
                     'AI_TRADER_ENVQ="사이 공백"\n'
                     "AI_TRADER_ENVTEST2=이미있음\n", encoding="utf-8")
        for k in ("AI_TRADER_ENVTEST", "AI_TRADER_ENVQ"):
            os.environ.pop(k, None)
        os.environ["AI_TRADER_ENVTEST2"] = "셸값"
        try:
            assert C._load_env(p) is True, ".env 를 못 읽었다"
            # 따옴표 없는 값은 앞뒤 공백을 턴다 — 키 뒤에 붙은 공백은 인증을 조용히 깨뜨린다
            assert os.environ["AI_TRADER_ENVTEST"] == "값", "따옴표 없는 값의 공백이 안 털렸다"
            # 따옴표 안의 공백은 보존한다 (따옴표를 쓴 이유가 그것이다)
            assert os.environ["AI_TRADER_ENVQ"] == "사이 공백", "따옴표 안 내용이 바뀌었다"
            assert os.environ["AI_TRADER_ENVTEST2"] == "셸값", "셸 값을 .env 가 덮었다"
            assert C._load_env(Path(tmp) / "없는파일") is False
        finally:
            for k in ("AI_TRADER_ENVTEST", "AI_TRADER_ENVQ", "AI_TRADER_ENVTEST2"):
                os.environ.pop(k, None)


def no_llm_key_still_trades_on_rules():
    """LLM 이 아예 없어도 무작위가 아니라 퀀트 점수로 매매해야 한다.

    이 PC 에 claude CLI 가 깔려 있으면 그쪽이 잡히므로, 여기서는 백엔드를 명시적으로 끈다.
    끈 상태에서도 매매가 되는지가 검사의 요지다.
    """
    feed = data.SyntheticFeed()
    b = bk.PaperBroker.fresh(10_000_000)
    prices = feed.prices(C.UNIVERSE)
    obs = data.observe(feed, C.UNIVERSE, with_news=False)
    before = C.BRAIN_BACKEND
    C.BRAIN_BACKEND = "off"
    try:
        v = brain.decide(b.snapshot(prices), obs)
    finally:
        C.BRAIN_BACKEND = before
    assert v["brain"] == "quant-fallback", f"퀀트 대역이 안 잡혔다: {v['brain']}"
    assert not brain.is_ai(v["brain"]), "퀀트 판단이 LLM 판단으로 분류됐다"
    assert all(brain.is_ai(x) is False for x in
               ("offline-stub", "quant-fallback", "guardrail", "error:Timeout", "refusal"))
    assert brain.is_ai("claude-opus-5"), "진짜 LLM 기록이 걸러졌다"

    # 점수가 매수선을 넘으면 실제로 사야 한다
    high = [{**o, "quant": {"score": 90.0, "reasons": ["테스트"], "parts": {}, "mode": "trend"}}
            for o in obs[:2]]
    out = brain.decide(b.snapshot(prices), high, allow_cli=False)
    orders = brain.validate(out["decisions"], b.snapshot(prices), prices)
    assert orders and all(d["action"] == "BUY" for d in orders), f"90점인데 안 샀다: {out['decisions']}"
    assert all(d["quantity"] > 0 for d in orders)

    # 점수가 매도선 아래면 보유를 정리해야 한다
    b.buy(obs[0]["symbol"], "STABLE", 3, prices[obs[0]["symbol"]])
    low = [{**obs[0], "quant": {"score": 5.0, "reasons": ["테스트"], "parts": {}, "mode": "trend"}}]
    out = brain.decide(b.snapshot(prices), low, allow_cli=False)
    assert [d["action"] for d in out["decisions"]] == ["SELL"], f"5점인데 안 팔았다: {out['decisions']}"

    # 관측 팩에 점수가 아예 없으면 배선 점검 스텁으로 떨어진다
    bare = [{k: x for k, x in o.items() if k != "quant"} for o in obs]
    assert brain.decide(b.snapshot(prices), bare, allow_cli=False)["brain"] == "offline-stub"


def unfilled_order_does_not_become_a_holding():
    """접수는 체결이 아니다. 창구가 체결 0 을 말하면 장부는 움직이지 않아야 한다.

    전에는 주문 응답을 받자마자 요청 수량 전부를 관측가로 장부에 넣고 FILLED 을
    적었다. 지정가가 호가에 닿지도 않았는데 보유가 늘고 현금이 빠졌으니, 그 뒤의
    주문가능금액·손절선·20% 상한·당일 손익이 전부 거짓 위에서 계산됐다.
    """
    class Fake(bk.Venue):
        market, name, CAN_CONFIRM = "KR", "가짜창구", True

        def __init__(self, filled, open_qty):
            self.filled, self.open_qty, self.sent = filled, open_qty, []

        def send(self, symbol, side, qty, price):
            self.sent.append((symbol, side, qty, price))
            return {"ord_no": "0000001", "venue": self.name}

        def confirm(self, sent, symbol, want_qty, want_price):
            state = ("FILLED" if self.filled and not self.open_qty else
                     "PARTIALLY_FILLED" if self.filled else "ACCEPTED")
            return {"filled_qty": self.filled, "fill_price": want_price,
                    "open_qty": self.open_qty, "state": state, "detail": ""}

    class Routed(bk.RoutedBroker):
        def __init__(self, **kw):
            bk.PaperBroker.__init__(self, **kw)
            self.venues, self.blocked = {}, {}

    # 1) 전량 미체결 — 장부가 그대로여야 한다.
    b = Routed.fresh(10_000_000)
    b.venues["KR"] = Fake(filled=0, open_qty=10)
    cash_before = dict(b.cash)
    fill = b.buy("005930", "AGGRESSIVE", 7, 100_000)
    assert b.venues["KR"].sent, "주문을 안 보냈다"
    assert not b.positions, f"미체결인데 보유가 생겼다: {b.positions}"
    assert b.cash == cash_before, f"미체결인데 현금이 빠졌다: {b.cash} != {cash_before}"
    rec = loop._filled(fill, "005930")
    assert rec["status"] == "ACCEPTED", rec["status"]
    assert not loop.did_fill(rec), "미체결을 체결로 센다"

    # 2) 부분 체결 — 체결된 3 주만 들어가야 한다.
    b = Routed.fresh(10_000_000)
    b.venues["KR"] = Fake(filled=3, open_qty=4)
    b.buy("005930", "AGGRESSIVE", 7, 100_000)
    assert b.positions["005930"].qty == 3, f"부분체결이 {b.positions['005930'].qty} 주로 들어갔다"
    rec = loop._filled(b.buy("005930", "AGGRESSIVE", 3, 100_000), "005930")
    assert rec["status"] == "PARTIALLY_FILLED" and rec["open_qty"] == 4, rec

    # 3) 확인을 못 하는 창구는 요청대로 넣되 확인했다고 적지 않는다.
    class Blind(Fake):
        CAN_CONFIRM = False
    b = Routed.fresh(10_000_000)
    b.venues["KR"] = Blind(filled=0, open_qty=0)
    rec = loop._filled(b.buy("005930", "AGGRESSIVE", 5, 100_000), "005930")
    assert rec["status"] == "ASSUMED", rec["status"]
    assert b.positions["005930"].qty == 5, "가정 경로의 동작이 바뀌었다"


def synced_account_does_not_invent_a_daily_loss():
    """동기화로 처음 본 실제 자산을 당일 손실로 읽지 않는다.

    fresh() 의 기준자산은 C.START_CASH 라는 설정값이고 실계좌와 무관하다. 1,000 만으로
    출발한 장부가 500 만 계좌를 처음 보면 거래 한 건 없이 -50% 가 되어 킬스위치가
    내려갔다. 반대로 같은 날 재시작이 누적 손실을 0 으로 지워서도 안 된다.
    """
    from datetime import date
    b = bk.PaperBroker.fresh(10_000_000)
    assert b.day_start_equity == 10_000_000 and b.baseline_day == ""

    # 첫 동기화: 실제 자산 500 만이 그날의 기준이 된다.
    b.cash = {k: 5_000_000 * w for k, w in C.SLEEVES.items()}
    b.positions = {}
    b.day = date.today().isoformat()
    assert b.adopt_account_baseline(b.equity({})) is True, "첫 동기화가 기준을 안 세웠다"
    assert b.day_start_equity == 5_000_000, b.day_start_equity
    assert abs(b.day_return_pct({})) < 0.001, f"무거래인데 당일 {b.day_return_pct({})}%"

    # 같은 날 재시작: 이미 그날 기준을 세웠으므로 손실을 지우지 않는다.
    b.cash = {k: 4_650_000 * w for k, w in C.SLEEVES.items()}   # 하루 -7%
    before = b.day_start_equity
    assert b.adopt_account_baseline(b.equity({})) is False, "같은 날 기준을 다시 세웠다"
    assert b.day_start_equity == before, "재시작이 기준자산을 다시 세워 손실을 지웠다"
    assert b.day_return_pct({}) < -6.9, b.day_return_pct({})


def policy_blind_replay_cannot_promote_a_policy():
    """정책을 읽지 않은 재생은 그 정책에 대한 평가가 아니다.

    allow_cli=False 인 과거 재생은 CLI/codex 백엔드를 퀀트 대역으로 바꾼다. 그러면
    '절대 매수 금지'와 '항상 매수'가 같은 주문을 낸다 — 그 점수 비교로 KEEP/REVERT 를
    적으면 읽지도 않은 글을 채점한 것이 기록으로 남는다.
    """
    obs = [{"symbol": "005930", "price": 1000,
            "quant": {"score": 72.0, "reasons": ["테스트"], "parts": {}, "mode": "trend"}}]
    b = bk.PaperBroker.fresh(10_000_000)
    snap = b.snapshot({"005930": 1000})

    old_backend = C.BRAIN_BACKEND
    try:
        C.BRAIN_BACKEND = "codex"
        blind = brain.decide(snap, obs, policy_text="절대 매수 금지", allow_cli=False)
        assert blind["policy_used"] is False, f"정책을 읽었다고 한다: {blind['brain']}"

        # 상반된 정책이 같은 결과를 낸다는 것이 이 표시가 필요한 이유다.
        other = brain.decide(snap, obs, policy_text="항상 전량 매수", allow_cli=False)
        assert [d["action"] for d in blind["decisions"]] == \
               [d["action"] for d in other["decisions"]], "정책이 실제로 반영됐다면 이 검사를 고쳐라"
        assert other["policy_used"] is False
    finally:
        C.BRAIN_BACKEND = old_backend

    # 퀀트 점수가 없으면 스텁이고, 그것도 정책을 읽지 않는다.
    bare = [{k: v for k, v in o.items() if k != "quant"} for o in obs]
    assert brain.decide(snap, bare, policy_text="무엇이든", allow_cli=False)["policy_used"] is False


def stop_loss_refreshes_the_snapshot_it_hands_to_brain():
    """손절 뒤 brain 에게 넘기는 스냅샷은 손절 뒤 장부여야 한다.

    손절이 보유를 정리했는데 손절 전 스냅샷을 넘기면 brain 은 없는 보유를 아직 있다고
    보고 그것을 팔라고 하며, validate 도 팔아서 생긴 현금을 모른 채 한도를 계산한다.
    """
    import inspect
    src = inspect.getsource(loop.cycle)
    sl = src.index("enforce_stop_loss(broker")
    decide = src.index("brain.decide(")
    between = src[sl:decide]
    assert "broker.snapshot(" in between, \
        "손절과 brain.decide 사이에 스냅샷 재생성이 없다 — 낡은 보유가 판단에 들어간다"

    # 행동으로도 본다: 손절이 보유를 지우면 재생성된 스냅샷에 그 보유가 없어야 한다.
    b = bk.PaperBroker.fresh(10_000_000)
    b.buy("005930", "AGGRESSIVE", 7, 100_000)      # 슬리브 4,000,000 의 17.5% — 20% 상한 아래
    crashed = {"005930": 80_000}                      # -20%, 손절 -15% 아래
    assert b.positions, "매수가 안 됐다"
    stale = b.snapshot(crashed)
    loop.enforce_stop_loss(b, crashed)
    assert not b.positions, "손절이 보유를 정리하지 않았다"
    assert stale["positions"], "낡은 스냅샷에는 보유가 남아 있어야 이 검사가 의미 있다"
    fresh_snap = b.snapshot(crashed)
    assert not fresh_snap["positions"], "재생성한 스냅샷에 정리된 보유가 남아 있다"


def cli_is_spawned_by_resolved_path():
    """CLI 를 이름만으로 띄우면 Windows 에서 실행만 조용히 죽는다.

    npm 이 깐 claude/codex 는 Windows 에서 'claude.CMD' 다. shutil.which 는 찾아내니
    have_codex() 와 check 화면은 ✓ 를 띄우는데, subprocess 는 확장자 없는 이름으로
    CreateProcess 를 못 해 WinError 2 로 죽는다. decide() 가 그 예외를 삼키므로
    사람은 LLM 이 판단한다고 믿고 실제로는 퀀트 점수로 매매하게 된다.
    그러니 spawn 에 넘어가는 argv[0] 은 which 가 찾아낸 그 경로여야 한다.
    """
    import shutil
    import subprocess as sp

    seen = []

    class Done:
        returncode = 0
        stdout = '{"result": "{}", "usage": {}}'
        stderr = ""

    old_run = brain.subprocess.run
    brain.subprocess.run = lambda cmd, **kw: (seen.append(cmd[0]), Done())[1]
    try:
        for name, call in (("claude", lambda: brain.cli_complete("s", "p")),
                           ("codex", lambda: brain.codex_complete("s", "p"))):
            seen.clear()
            try:
                call()
            except Exception:
                pass                      # 응답 파싱까지는 볼 필요 없다 — argv[0] 만 본다
            assert seen, f"{name} 를 띄우지 않았다"
            want = shutil.which(name)
            if want:                      # CLI 가 없는 기계에서는 이름 그대로가 정답이다
                assert seen[0] == want, f"{name} 를 이름만으로 띄운다: {seen[0]} != {want}"
    finally:
        brain.subprocess.run = old_run

    # 위 단언이 통과해도 실제로 띄울 수 있는지는 별개다 — 있으면 한 번 눌러본다.
    for name in ("claude", "codex"):
        if shutil.which(name):
            r = sp.run([C.cli_path(name), "--version"], capture_output=True, timeout=120)
            assert r.returncode == 0, f"{name} --version 이 {r.returncode} 로 죽는다"


def claude_limit_falls_back_to_codex():
    """auto에서 Claude 구독 한도가 끝나면 같은 판단을 Codex CLI가 이어받아야 한다."""
    old_backend = C.BRAIN_BACKEND
    old_claude = brain.cli_complete
    old_codex = brain.codex_complete
    old_quota = brain._CLAUDE_QUOTA_UNTIL
    old_model = C.CODEX_MODEL
    C.BRAIN_BACKEND = "auto"
    # 이름은 CODEX_MODEL 을 따라간다 — .env 가 모델을 지정해 두면 'codex' 로 시작하지
    # 않으므로, 점검은 사람의 설정에 기대지 않고 자기 값을 박아 둔다.
    C.CODEX_MODEL = ""
    brain._CLAUDE_QUOTA_UNTIL = 0.0
    brain.cli_complete = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("usage limit reached"))
    brain.codex_complete = lambda *a, **kw: (
        '{"market_view":"ok","lesson":"","watchlist":[],"decisions":[]}',
        {"input": 10, "output": 5})
    try:
        out = brain._local_decide("system", "prompt")
        assert out["brain"].endswith("(cli)") and out["brain"].startswith("codex"), out
        # 한도는 영구가 아니라 쿨다운이다 — 지금은 막히고, 시간이 지나면 다시 Claude로 간다.
        assert brain._CLAUDE_QUOTA_UNTIL > time.time(), "한도 초과를 다음 사이클에 또 Claude로 보낸다"
    finally:
        C.BRAIN_BACKEND = old_backend
        brain.cli_complete = old_claude
        brain.codex_complete = old_codex
        brain._CLAUDE_QUOTA_UNTIL = old_quota
        C.CODEX_MODEL = old_model


def news_reports_dead_feeds_instead_of_going_quiet():
    """매체 피드가 죽으면 조용히 빈 화면이 되면 안 된다 — 못 받았다고 말해야 한다."""
    from . import news as N
    assert len(N.FEEDS) >= 5, f"수집 매체가 너무 적다: {len(N.FEEDS)}"
    for f in N.FEEDS:
        assert {"source", "category", "url"} <= set(f), f"피드 정의가 불완전하다: {f}"
        assert f["url"].startswith("http"), f
    # 죽은 주소는 예외를 올리지 않고 unavailable 로 돌려준다 (네트워크 없이 즉시 실패)
    dead = N.fetch_feed({"source": "테스트", "category": "x",
                         "url": "http://127.0.0.1:9/없는피드"}, 3)
    assert dead and dead[0].get("unavailable"), f"죽은 피드가 조용히 넘어갔다: {dead}"
    assert dead[0]["source"] == "테스트", "어느 매체가 죽었는지 안 적혔다"

    # 시각 파싱: RFC822 를 읽고, 못 읽으면 지어내지 않고 빈 문자열
    import xml.etree.ElementTree as ET
    node = ET.fromstring("<item><title>t</title><pubDate>Fri, 12 Sep 2026 16:19:00 +0900</pubDate></item>")
    assert N._when(node).startswith("2026-09-12"), N._when(node)
    assert N._when(ET.fromstring("<item><pubDate>엉터리</pubDate></item>")) == ""
    assert N._when(ET.fromstring("<item></item>")) == ""
    assert N._clean(" <b>제목</b>\n 둘 ") == "제목 둘", N._clean(" <b>제목</b>\n 둘 ")


def start_button_cannot_turn_on_live_trading():
    """버튼은 루프를 띄울 뿐이다. 실계좌로 넘어가는 결정은 .env 에서 사람이 한다."""
    from . import engine as E
    args, mode = E._argv()
    assert args[1:3] == ["-m", "ai_trader.loop"], args
    if C.LIVE_TRADING and C.have_broker_keys():
        assert "--live" in args, f"실주문 허용인데 모의로 뜬다: {args}"
    else:
        assert "--live" not in args, f"실주문 차단인데 --live 가 붙었다: {args}"
        assert "--paper" in args, args
    # 버튼 경로 어디에서도 AI_TRADER_LIVE 를 쓰지 않는다
    src = (Path(E.__file__).read_text(encoding="utf-8"))
    assert "AI_TRADER_LIVE" not in src.split('"""', 2)[2], "엔진이 실주문 스위치를 건드린다"
    assert not E._alive(None) and not E._alive(0), "없는 pid 를 살아있다고 한다"
    assert E.stop()["ok"] is False, "안 돌고 있는데 정지가 성공했다고 한다"

    from . import dashboard as D
    assert set(D.ACTIONS) == {"/api/engine/start", "/api/engine/stop", "/api/engine/once"}
    for path in D.ACTIONS:  # 상태를 바꾸는 경로가 GET 으로 열리면 안 된다
        assert path not in D.ROUTES, f"{path} 가 GET 으로도 열린다"


def every_toss_path_exists_in_the_docs():
    """코드가 부르는 토스 경로가 문서에 실재해야 한다. 지어낸 경로는 키를 넣는 순간 404 다."""
    import re
    doc = (C.RESEARCH / "toss_openapi_reference.md").read_text(encoding="utf-8")
    documented = set(re.findall(r"`(?:GET|POST) (/[^`{]*)", doc))
    called = set()
    for mod in ("broker", "data"):
        src = (Path(__file__).parent / f"{mod}.py").read_text(encoding="utf-8")
        called |= set(re.findall(r'TOSS_BASE\}(/[\w/.-]+)', src))
        called |= set(re.findall(r'_get\("(/[\w/.-]+)"', src))
    assert called, "토스 경로를 하나도 못 찾았다 — 이 검사가 헛돌고 있다"
    unknown = {p for p in called if not any(p.startswith(d.rstrip("/")) for d in documented)}
    assert not unknown, f"문서에 없는 토스 경로를 부른다: {sorted(unknown)}"


def feeds_follow_the_keys_you_have():
    """시세는 주문과 같은 창구(토스)에서 온다. 키가 없으면 합성 시장이다."""
    # 가격 0 인 종목은 주문이 되면 안 된다 — validate 가 걸러야 한다
    b = bk.PaperBroker.fresh(10_000_000)
    out = brain.validate([{"symbol": "005930", "action": "BUY", "sleeve": "STABLE",
                           "quantity": 1, "confidence": 1, "reason": ""}],
                         b.snapshot({}), {"005930": 0})
    assert out == [], "가격 0 인 종목에 주문이 나갔다"

    want = "toss" if C.have_broker_keys() else "synthetic"
    assert data.make_feed(paper=True, live_data=True).source == want

    from . import check as CK
    for key in ("TOSS_CLIENT_ID", "TOSS_CLIENT_SECRET", "ANTHROPIC_API_KEY", "AI_TRADER_LIVE"):
        assert key in CK.ENV_TEMPLATE, f".env 안내에 {key} 가 빠졌다"
    assert "AI_TRADER_LIVE=0" in CK.ENV_TEMPLATE, ".env 기본값이 실주문 허용이면 안 된다"


def sector_comes_from_data_not_from_a_human():
    """섹터는 사람이 입력하지 않는다. KIND 업종(국장) · yfinance sector(미장) 에서 온다."""
    from . import sectors as S
    table = S.load(refresh=True)
    assert isinstance(table, dict)
    if table:  # 유니버스를 아직 안 받았으면 비어 있는 게 맞다
        assert S.of("005930"), "국장 대장주 섹터가 비었다 — universe.parquet 에 sector 열이 없다"
    assert S.of("없는종목코드") == "", "모르는 종목의 섹터를 지어냈다"

    pack = data.observe(data.SyntheticFeed(), C.UNIVERSE[:2], with_news=False)
    assert all("sector" in r for r in pack), "관측 팩에 섹터가 안 실렸다"
    assert all(isinstance(r["sector"], str) for r in pack), "섹터가 문자열이 아니다"

    # 섹터는 관측치다 — 여기서 매매 규칙이 되면 판단 주체가 둘이 된다
    src = Path(S.__file__).read_text(encoding="utf-8")
    for banned in ("BUY", "SELL", "buy_above", "sell_below", "STOP_LOSS"):
        assert banned not in src, f"섹터 모듈이 매매 판단을 한다: {banned}"


def orders_route_by_market():
    """국내·해외 모두 토스지만 창구는 시장별로 갈린다. 잘못 가면 주문 규칙이 틀린다."""
    assert C.market_of("005930") == "KR" and C.market_of("247540") == "KR"
    assert C.market_of("AAPL") == "US" and C.market_of("BRK.B") == "US"
    for bad in ("", "12345", "1234567", "005930.KS", "한국"):
        try:
            C.market_of(bad)
        except ValueError:
            continue
        raise AssertionError(f"모르는 표기를 추측해서 라우팅했다: {bad!r}")
    assert set(bk.VENUES) == set(C.MARKETS), "시장과 창구가 안 맞는다"
    assert bk.VENUES["KR"].market == "KR" and bk.VENUES["US"].market == "US"

    # 키가 없는 시장은 조용히 넘어가지 않고 이유를 말해야 한다
    for market, cls in bk.VENUES.items():
        why = cls.unavailable()
        assert bool(why) != C.have_broker_keys(), f"{market} 창구의 가용 판정이 키 상태와 어긋난다: {why!r}"

    # 창구가 없는 시장 주문은 장부를 건드리기 전에 막혀야 한다
    class Deaf(bk.RoutedBroker):
        def __init__(self, **kw):
            bk.PaperBroker.__init__(self, **kw)
            self.venues, self.blocked = {}, {"KR": "키 없음", "US": "키 없음"}
            self.mode = "routed:none"
    d = Deaf.fresh(10_000_000)
    before = dict(d.cash)
    try:
        d.buy("005930", "STABLE", 1, 70_000)
    except bk.Rejected as exc:
        assert "KR" in str(exc), exc
    else:
        raise AssertionError("창구도 없이 주문이 나갔다")
    assert d.cash == before and not d.positions, "막힌 주문이 장부를 바꿨다"


def watch_wakes_on_events_not_on_the_clock():
    """감시 루프는 사건이 나면 남은 시간을 버려야 한다. 안 그러면 손절이 15분 늦는다."""
    from . import loop as _loop
    class Pos:
        def __init__(self, sym, avg):
            self.symbol, self.qty, self.avg, self.sleeve = sym, 1.0, avg, "STABLE"
    class B:
        def __init__(self): self.positions = {"005930": Pos("005930", 100000.0)}
        def check_kill_switch(self, p): return None
        def stop_loss_breaches(self, p): return []
        def save(self): pass
    class F:
        def __init__(self, px, open_=True): self.px, self._open = px, open_
        def prices(self, syms): return {s: self.px for s in syms}
        def is_open(self): return self._open
    assert _loop.watch(B(), F(112000.0), 5).startswith("take_profit"), "익절 문턱을 못 본다"
    assert _loop.watch(B(), F(100000.0, open_=False), 5) == "market_closed", "마감을 못 본다"
    assert _loop.watch(B(), F(100000.0), 4) == "", "사건도 없는데 깨웠다"


def market_gate_knows_when_it_is_guessing():
    from datetime import datetime
    assert data.session_now(datetime(2026, 9, 16, 11, 0, tzinfo=data.KST)), "정규장인데 닫혔다고 한다"
    assert not data.session_now(datetime(2026, 9, 16, 22, 0, tzinfo=data.KST)), "밤 10시에 장이 열렸다"
    assert not data.session_now(datetime(2026, 9, 16, 8, 30, tzinfo=data.KST)), "개장 전에 장이 열렸다"
    # 2026-09-14 신설된 애프터마켓(16:00~20:00). 기본값은 정규장만이라 아직 닫혀 있어야 한다.
    assert not data.session_now(datetime(2026, 9, 16, 17, 0, tzinfo=data.KST)), \
        "확인도 안 된 애프터마켓에 주문을 내려 한다"
    assert data.session_label(datetime(2026, 9, 16, 17, 0, tzinfo=data.KST)) == "after", \
        "애프터마켓 시간을 못 알아본다"
    # 폐지된 시간외단일가(16:00~18:00)가 아니라 애프터마켓이 그 자리를 덮는다
    assert data.KRX_SESSIONS["after"] == (16 * 60, 20 * 60), "애프터마켓 시간이 어긋났다"
    assert data.session_label(datetime(2026, 9, 16, 15, 35, tzinfo=data.KST)) == "", \
        "15:30~15:40 은 어느 세션도 아니다"
    assert data.us_session_now(datetime(2026, 9, 16, 10, 0, tzinfo=data.ET)), "미국 정규장이 닫혔다"
    assert not data.us_session_now(datetime(2026, 9, 16, 16, 0, tzinfo=data.ET)), "미국 마감 뒤 장이 열렸다"
    assert not data.us_session_now(datetime(2026, 9, 16, 15, 1, tzinfo=data.ET),
                                   order_amount=True), "소수점 주문 마감 뒤 주문을 허용했다"


def paper_never_trades_on_real_orders():
    synthetic = data.make_feed(paper=True)
    assert synthetic.source == "synthetic" and synthetic.is_open(), "기본 모의는 시뮬레이터여야 한다"
    sim = data.make_feed(paper=True, live_data=True)
    want = "toss" if C.have_broker_keys() else "synthetic"
    assert sim.source == want, f"모의투자 피드가 {sim.source} (기대: {want})"
    assert bk.make_broker(paper=True).mode == "paper", "모의투자가 실계좌 브로커를 잡았다"



def toss_token_is_shared_not_fought_over():
    """토스는 클라이언트당 토큰 하나만 살린다. 창구·피드·대시보드가 각자 발급하면
    서로의 토큰을 token-revoked 로 죽인다 — 발급은 한 번, 401 이면 그때 다시."""
    import requests as _rq
    saved = (C.LAB, C.TOSS_CLIENT_ID, bk.requests.post)
    issued = []

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self): return {"access_token": f"tok{len(issued)}", "expires_in": 3600}

    def fake_post(url, **kw):
        issued.append(kw["data"]["client_id"])
        return Resp()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            C.LAB, C.TOSS_CLIENT_ID = Path(tmp), "cid-A"
            bk.requests.post = fake_post
            a, b, k = bk.TossVenue(), bk.TossVenue(), bk.TossKRVenue()
            assert a.token() == b.token() == k.token() == "tok1", "창구마다 토큰을 따로 받았다"
            assert len(issued) == 1, f"토큰을 {len(issued)}번 발급했다"
            # 401 을 받은 토큰만 버리고 다시 받는다
            r = _rq.Response(); r.status_code = 401
            r.request = _rq.Request("GET", "http://x",
                                    headers={"Authorization": "Bearer tok1"}).prepare()
            a._on_response(r)
            assert b.token() == "tok2" and len(issued) == 2, "401 뒤에 새 토큰을 안 받았다"
            bk.TossVenue.drop_token("tok1")   # 이미 바뀐 토큰을 지우라는 요청은 무시한다
            assert a.token() == "tok2" and len(issued) == 2, "남의 새 토큰을 지웠다"
            # 키를 바꾸면 옛 키의 토큰을 쓰지 않는다
            C.TOSS_CLIENT_ID = "cid-B"
            assert a.token() == "tok3" and issued[-1] == "cid-B", "옛 키의 토큰을 썼다"
            mode = (Path(tmp) / "toss_token.json").stat().st_mode & 0o777
            assert mode == 0o600, f"토큰 파일 권한이 {oct(mode)}"
    finally:
        C.LAB, C.TOSS_CLIENT_ID, bk.requests.post = saved


def toss_alone_trades_both_markets():
    """토스 키 하나로 국내·해외 주문이 다 나가야 한다."""
    assert bk.VENUES == {"KR": bk.TossKRVenue, "US": bk.TossVenue}
    assert bk.TossKRVenue.market == "KR" and bk.TossKRVenue.CURRENCY == "KRW"
    assert bk.TossVenue.CURRENCY == "USD"

    body = bk.TossKRVenue.order_body("005930", "BUY", 3, 70_050)
    assert body["orderType"] == "LIMIT" and body["quantity"] == "3", body
    assert body["price"] == "70000", f"호가단위(100원)에 안 맞췄다: {body['price']}"
    assert bk.TossKRVenue.order_body("005930", "SELL", 1, 1_234)["price"] == "1234"
    for bad in (0, 1.5):
        try:
            bk.TossKRVenue.order_body("005930", "BUY", bad, 70_000)
        except bk.Rejected:
            continue
        raise AssertionError(f"국내에 {bad} 주 주문을 만들었다")

    # 보유 응답은 두 시장이 섞여 온다 — 각 창구는 자기 시장만 가져가야 한다
    rows = {"result": {"items": [
        {"symbol": "005930", "marketCountry": "KR", "quantity": "10",
         "averagePurchasePrice": "70000"},
        {"symbol": "AAPL", "marketCountry": "US", "quantity": "0.5",
         "averagePurchasePrice": "190.1"}]}}
    kr, us = bk.TossKRVenue(), bk.TossVenue()
    kr.holdings = us.holdings = lambda: rows
    assert [p["symbol"] for p in kr.positions()] == ["005930"], kr.positions()
    assert [p["symbol"] for p in us.positions()] == ["AAPL"], us.positions()


def toss_fills_are_read_from_the_ledger():
    """토스 접수는 체결이 아니다. 지정가가 안 닿았으면 장부가 움직이면 안 된다."""
    def venue(status, filled, avg=None, qty="10"):
        v = bk.TossKRVenue()
        v.CONFIRM_WAIT = 0
        v.order_detail = lambda oid: {"result": {
            "orderId": oid, "status": status, "quantity": qty,
            "execution": {"filledQuantity": str(filled), "averageFilledPrice": avg}}}
        return v
    sent = {"ord_no": "OID-1", "venue": "토스증권(국내)"}

    b = bk.PaperBroker.fresh(10_000_000)
    cash = dict(b.cash)
    fill = bk._settle(b, venue("PENDING", 0), sent, "005930", "STABLE", "BUY", 10, 70_000)
    assert not b.positions and b.cash == cash, "미체결 지정가가 보유가 됐다"
    conf = fill["confirm"]
    assert conf["state"] == "ACCEPTED" and conf["open_qty"] == 10, conf

    bk._settle(b, venue("PARTIAL_FILLED", 4, "69900"), sent, "005930", "STABLE", "BUY", 10, 70_000)
    assert b.positions["005930"].qty == 4, "부분체결 수량이 아닌 요청 수량이 들어갔다"
    assert b.positions["005930"].avg == 69_900, "체결가가 아닌 관측가로 적었다"

    c = venue("REJECTED", 0).confirm(sent, "005930", 10, 70_000)
    assert c["state"] == "REJECTED" and c["open_qty"] == 0, c
    c = venue("FILLED", 10, None).confirm(sent, "005930", 10, 70_000)
    assert c["state"] == "UNKNOWN" and c["filled_qty"] == 0, "체결가 없이 체결을 지어냈다"
    c = venue("FILLED", 10, "70100").confirm({}, "005930", 10, 70_000)
    assert c["state"] == "UNKNOWN", "주문번호도 없이 체결을 확인했다"


def toss_buys_and_sells_both_markets():
    """토스 하나로 국장·미장 매수·매도가 주문 본문 → 체결 확인 → 장부까지 끝까지 간다."""
    class Resp:
        def __init__(self, body, code=200): self.body, self.status_code, self.text = body, code, ""
        def json(self): return self.body
        def raise_for_status(self): pass

    class FakeToss:
        """주문은 접수 즉시 전량 체결된 것으로 답한다. 지정가는 그 가격, 금액주문은 그 금액만큼."""
        def __init__(self): self.orders, self.headers = {}, []
        def post(self, url, headers=None, json=None, timeout=None):
            self.headers.append(headers)
            oid = f"O{len(self.orders) + 1}"
            self.orders[oid] = json
            return Resp({"result": {"orderId": oid, "clientOrderId": json["clientOrderId"]}})
        def get(self, url, headers=None, params=None, timeout=None):
            o = self.orders[url.rsplit("/", 1)[-1]]
            px = o.get("price") or "212.04"
            qty = o.get("quantity") or format(float(o["orderAmount"]) / float(px), ".6f")
            return Resp({"result": {"status": "FILLED", "quantity": qty, "execution": {
                "filledQuantity": qty, "averageFilledPrice": px}}})

    def venue(cls, fake):
        v = cls()
        v.session, v._seq, v.token, v.CONFIRM_WAIT = fake, "7", (lambda: "t"), 0
        return v

    class Toss(bk.RoutedBroker):
        def __init__(self, **kw):
            bk.PaperBroker.__init__(self, **kw)
            self.fake = FakeToss()
            self.venues = {"KR": venue(bk.TossKRVenue, self.fake),
                           "US": venue(bk.TossVenue, self.fake)}
            self.blocked, self.mode = {}, "routed:toss"

    saved = C.LIVE_TRADING
    try:
        # 실주문 스위치가 꺼져 있으면 아무것도 안 나가고 장부도 그대로다
        C.LIVE_TRADING = False
        b = Toss.fresh(10_000_000)
        for sym, qty, px in (("005930", 3, 70_000), ("AAPL", 2, 190.0)):
            try:
                b.buy(sym, "STABLE", qty, px)
            except bk.Rejected as exc:
                assert "AI_TRADER_LIVE" in str(exc), exc
            else:
                raise AssertionError(f"AI_TRADER_LIVE=0 인데 {sym} 주문이 나갔다")
        assert not b.fake.orders and not b.positions, "스위치가 꺼져 있는데 주문·장부가 움직였다"

        C.LIVE_TRADING = True
        b = Toss.fresh(10_000_000)
        b.buy("005930", "STABLE", 3, 70_050)          # 국장 매수
        b.buy("AAPL", "STABLE", 2, 190.129)           # 미장 정수 매수
        b.buy("NVDA", "AGGRESSIVE", 0.017, 212.04)    # 미장 소수점 매수
        assert b.positions["005930"].qty == 3 and b.positions["005930"].avg == 70_000
        assert b.positions["AAPL"].qty == 2 and b.positions["AAPL"].avg == 190.12
        assert b.positions["NVDA"].qty > 0, "소수점 매수가 장부에 안 들어갔다"
        b.sell("005930", 3, 71_000)                   # 국장 매도
        b.sell("AAPL", 2, 195.0)                      # 미장 매도
        assert "005930" not in b.positions and "AAPL" not in b.positions, b.positions

        sent = list(b.fake.orders.values())
        kr_buy, us_buy, frac, kr_sell, us_sell = sent
        assert kr_buy == {**kr_buy, "symbol": "005930", "side": "BUY", "orderType": "LIMIT",
                          "price": "70000", "quantity": "3"}, kr_buy
        assert us_buy == {**us_buy, "symbol": "AAPL", "side": "BUY", "orderType": "LIMIT",
                          "price": "190.12", "quantity": "2"}, us_buy
        assert frac["orderType"] == "MARKET" and "orderAmount" in frac and "quantity" not in frac, frac
        assert kr_sell["side"] == "SELL" and kr_sell["price"] == "71000", kr_sell
        assert us_sell["side"] == "SELL" and us_sell["price"] == "195.00", us_sell
        assert all(h.get("X-Tossinvest-Account") == "7" for h in b.fake.headers), "계좌 헤더 없이 주문했다"
        assert b.realized["STABLE"] > 0, "매도 차익이 장부에 안 남았다"
    finally:
        C.LIVE_TRADING = saved


def watch_ignores_holdings_in_a_closed_market():
    """미장 시간에 국장 보유를 어제 종가로 재지 않는다. 익절이 몇 초마다 다시 걸려
    LLM 을 밤새 깨우고 닫힌 시장에 주문을 내게 된다."""
    from . import loop as _loop
    class Pos:
        def __init__(self, sym, avg):
            self.symbol, self.qty, self.avg, self.sleeve = sym, 1.0, avg, "STABLE"
    class B:
        def __init__(self): self.positions = {"005930": Pos("005930", 100000.0),
                                              "AAPL": Pos("AAPL", 100.0)}
        def check_kill_switch(self, p): return None
        def stop_loss_breaches(self, p): return []
        def save(self): pass
    class F:   # 미장만 열려 있다. 국장 보유는 어제 종가로 +20% 다.
        def prices(self, syms): return {"005930": 120000.0, "AAPL": 100.0}
        def is_open(self): return True
        def is_open_for(self, s): return C.market_of(s) == "US"
    assert _loop.watch(B(), F(), 4) == "", "닫힌 시장 보유의 어제 종가로 익절을 걸었다"


def watch_reacts_on_every_trade_tick():
    """토스 키가 있으면 감시는 주기가 없다 — 웹소켓 체결 한 건에 손절이 나간다.
    끊기면 다시 붙고, 토큰이 죽었다는 프레임이면 토큰을 버리고 새로 받는다."""
    import json as _json
    from . import loop as _loop

    class WS:
        def __init__(self, frames): self.frames, self.sent, self.closed = list(frames), [], False
        def send(self, m): self.sent.append(m)
        def recv(self, timeout=None):
            if not self.frames:
                raise TimeoutError
            return _json.dumps(self.frames.pop(0))
        def close(self): self.closed = True

    tick = lambda px: {"type": "message", "topic": "trade:kr:005930", "data": {
        "price": str(px), "volume": "3", "timestamp": "2026-03-25T09:30:42+09:00",
        "currency": "KRW"}}
    ack = {"type": "subscriptions", "subscribed": ["trade:kr:005930"], "rejected": []}

    class Auth:
        def __init__(self): self.dropped = []
        def token(self): return "t%d" % len(self.dropped)
        def drop_token(self, tok): self.dropped.append(tok)

    def run(sockets, rest=100_000.0):
        auth, opened = Auth(), []
        def connect(url, headers):
            assert url == C.TOSS_WS and headers["Authorization"].startswith("Bearer "), headers
            if not sockets:
                raise ConnectionRefusedError("웹소켓 불통")
            opened.append(sockets.pop(0))
            return opened[-1]
        class Feed:
            def trade_stream(self): return data.TossTradeStream(auth, connect=connect)
            def prices(self, syms): return {s: rest for s in syms}   # REST 시세
            def is_open(self): return True
            def is_open_for(self, s): return True
        b = bk.PaperBroker.fresh(10_000_000)
        b.save = lambda *a, **k: None          # 점검이 실제 장부를 덮지 않게
        b.buy("005930", "STABLE", 10, 100_000)
        started = _time.time()
        woke = _loop.watch(b, Feed(), 60)
        return woke, _time.time() - started, b, auth, opened

    import time as _time
    # 1) 체결 99,000 은 넘기고 80,000(-20%) 에서 바로 손절 — 60 초 창을 기다리지 않는다.
    woke, took, b, auth, opened = run([WS([ack, tick(99_000), tick(80_000)])])
    assert woke == "stop_loss" and "005930" not in b.positions, (woke, b.positions)
    assert took < 5, f"체결이 왔는데 {took:.1f}초 걸렸다"
    assert _json.loads(opened[0].sent[0]) == [{"type": "trade:kr", "codes": ["005930"]}], opened[0].sent
    assert opened[0].closed, "연결을 안 닫았다 — 계정당 2개 한도에서 다음 연결이 밀린다"

    # 2) 토큰 무효 프레임 → 토큰 버리고 다시 연결 → 그 연결의 체결로 손절
    revoked = {"type": "error", "error": {"code": "auth-revoked", "message": "토큰 만료"}}
    woke, took, b, auth, opened = run([WS([ack, revoked]), WS([ack, tick(80_000)])])
    assert woke == "stop_loss", woke
    assert len(opened) == 2 and auth.dropped == ["t0"], (len(opened), auth.dropped)
    assert took < 5, f"재연결이 {took:.1f}초 걸렸다"

    # 3) 웹소켓이 아예 안 붙어도 손을 놓지 않는다 — REST 로 본 손절선 이탈을 잡는다.
    #    (시작가 확인이 이미 잡으므로, 시작가는 멀쩡하고 그 뒤에 떨어지는 경우를 본다)
    calls = {"n": 0}
    def falling(syms):
        calls["n"] += 1
        return {s: 100_000.0 if calls["n"] == 1 else 80_000.0 for s in syms}
    saved_poll = C.WATCH_SECONDS
    C.WATCH_SECONDS = 1
    try:
        auth, opened = Auth(), []
        class Dead:
            def trade_stream(self):
                return data.TossTradeStream(auth, connect=lambda u, h: (_ for _ in ()).throw(
                    ConnectionRefusedError("웹소켓 불통")))
            prices = staticmethod(falling)
            def is_open(self): return True
            def is_open_for(self, s): return True
        b = bk.PaperBroker.fresh(10_000_000)
        b.save = lambda *a, **k: None
        b.buy("005930", "STABLE", 10, 100_000)
        started = _time.time()
        woke = _loop.watch(b, Dead(), 60)
        assert woke == "stop_loss", f"웹소켓이 죽자 감시도 죽었다: {woke!r}"
        assert _time.time() - started < 10, f"{_time.time() - started:.1f}초 걸렸다"
    finally:
        C.WATCH_SECONDS = saved_poll


def markets_trade_only_in_regular_sessions():
    """국장·미장 모두 정규장에만 돈다 (사용자 결정). 프리·애프터·데이마켓은 토스가 주문을 받아도
    닫힌 것으로 본다. 시각은 토스 달력이 정한다 — 서머타임·휴장일을 코드가 외우지 않는다."""
    from datetime import datetime as _dt
    def day(date, nxt):
        s = lambda a, b: {"startTime": f"{date}T{a}:00+09:00", "endTime": f"{b}:00+09:00"}
        return {"date": date, "integrated": {
            "preMarket": s("08:00", f"{date}T09:00"), "regularMarket": s("09:00", f"{date}T15:30"),
            "afterMarket": s("15:30", f"{date}T20:00")}}, {"date": date,
            "dayMarket": s("09:00", f"{date}T16:50"), "preMarket": s("17:00", f"{date}T22:30"),
            "regularMarket": s("22:30", f"{nxt}T05:00"), "afterMarket": {
                "startTime": f"{nxt}T05:00:00+09:00", "endTime": f"{nxt}T07:00:00+09:00"}}
    kr24, us24 = day("2026-03-24", "2026-03-25")
    kr25, us25 = day("2026-03-25", "2026-03-26")
    kr26, us26 = day("2026-03-26", "2026-03-27")
    cal = {"KR": {"result": {"previousBusinessDay": kr24, "today": kr25, "nextBusinessDay": kr26}},
           "US": {"result": {"previousBusinessDay": us24, "today": us25, "nextBusinessDay": us26}}}

    assert len(data.calendar_sessions(cal["KR"])) == 3 and len(data.calendar_sessions(cal["US"])) == 3, \
        "정규장 말고 다른 세션도 열린 것으로 셌다"
    assert data.calendar_sessions({"result": {"today": {"foo": 1}}}) is None, "모르는 형태를 추측했다"
    assert data.calendar_sessions({"isOpen": True}) is None

    class Feed(data.TossFeed):
        def _get(self, path, **params): return cal[path.rsplit("/", 1)[-1]]
    saved_dt, saved_uni = data.datetime, C.UNIVERSE
    C.UNIVERSE = ["005930", "AAPL"]
    try:
        for when, kr, us in (("2026-03-25T07:30", False, False),
                             ("2026-03-25T08:10", False, False),   # 국장 NXT 프리마켓 — 안 한다
                             ("2026-03-25T09:00", True, False),    # 국장 정규 개장
                             ("2026-03-25T12:00", True, False),    # 국장 정규, 미장 데이마켓 — 미장은 안 한다
                             ("2026-03-25T15:30", False, False),   # 국장 마감
                             ("2026-03-25T18:00", False, False),   # 국장 애프터 + 미장 프리 — 둘 다 안 한다
                             ("2026-03-25T23:00", False, True),    # 미장 정규
                             ("2026-03-26T03:00", False, True),    # 자정 넘은 미장 정규
                             ("2026-03-26T06:00", False, False)):  # 미장 애프터 — 안 한다
            t = _dt.fromisoformat(when + ":00+09:00")
            class Frozen(_dt):
                @classmethod
                def now(cls, tz=None): return t.astimezone(tz) if tz else t
            data.datetime = Frozen
            f = Feed()
            assert (f.is_open("KR"), f.is_open("US")) == (kr, us), f"{when}: {(f.is_open('KR'), f.is_open('US'))}"
            assert f.is_open() == (kr or us), when
            assert f.is_open_for("005930") == kr and f.is_open_for("AAPL") == us, when
        # 국장 휴장일: integrated 가 null 이면 낮에도 닫혀 있다 (공휴일을 거른다)
        cal["KR"]["result"]["today"] = {"date": "2026-03-25", "integrated": None}
        t = _dt.fromisoformat("2026-03-25T10:00:00+09:00")
        assert Feed().is_open("KR") is False, "휴장일에 국장이 열렸다"
    finally:
        data.datetime, C.UNIVERSE = saved_dt, saved_uni

def toss_orders_screen_shows_the_ledger():
    """주문 현황은 토스 원장 그대로다. 종료된 주문의 남은 수량을 미체결로 세지 않는다."""
    class Resp:
        status_code, text = 200, ""
        def __init__(self, body): self.body = body
        def json(self): return self.body
    order = lambda oid, sym, side, st, q, f, px, cur: {
        "orderId": oid, "symbol": sym, "side": side, "status": st, "quantity": q, "price": px,
        "currency": cur, "orderedAt": "2026-03-25T09:3%s:00.000+09:00" % oid[-1],
        "execution": {"filledQuantity": f, "averageFilledPrice": px if f != "0" else None}}
    pages = {("OPEN", None): {"orders": [order("O1", "005930", "BUY", "PARTIAL_FILLED",
                                               "10", "4", "70000", "KRW")], "hasNext": False},
             ("CLOSED", None): {"orders": [order("O2", "AAPL", "SELL", "FILLED",
                                                 "2", "2", "212.04", "USD")],
                                "hasNext": True, "nextCursor": "c2"},
             ("CLOSED", "c2"): {"orders": [order("O3", "005930", "BUY", "PARTIAL_FILLED",
                                                 "5", "1", "69900", "KRW")], "hasNext": False}}
    seen = []
    class Fake:
        def get(self, url, headers=None, params=None, timeout=None):
            seen.append(params)
            return Resp({"result": pages[(params["status"], params.get("cursor"))]})
    v = bk.TossVenue.__new__(bk.TossVenue)
    v.session, v._seq, v.token = Fake(), "7", (lambda: "t")
    rows = {r["order_no"]: r for r in v.orders()}
    assert len(seen) == 3 and seen[0]["from"] == seen[0]["to"], f"오늘 주문만 다 읽지 않았다: {seen}"
    assert rows["O1"]["open_qty"] == 6 and rows["O1"]["state"] == "부분체결", rows["O1"]
    assert rows["O3"]["open_qty"] == 0, "끝난 주문의 남은 수량을 미체결로 셌다"
    assert rows["O2"]["side"] == "매도" and rows["O2"]["currency"] == "USD", rows["O2"]
    assert rows["O2"]["filled_price"] == 212.04 and rows["O3"]["filled_price"] == 69_900


class _TossResp:
    def __init__(self, body, code=200):
        self.body, self.status_code, self.text = body, code, str(body)
    def json(self): return self.body
    def raise_for_status(self): pass


class _FakeToss:
    """주문은 받는 즉시 전량 체결된 것으로 답한다. refuse(body) 가 참이면 422 로 거부한다."""
    def __init__(self, refuse=lambda body: None):
        self.orders, self.refuse = {}, refuse
    def post(self, url, headers=None, json=None, timeout=None):
        code = self.refuse(json)
        if code:
            return _TossResp({"error": {"code": code, "message": "거부"}}, 422)
        oid = f"O{len(self.orders) + 1}"
        self.orders[oid] = json
        return _TossResp({"result": {"orderId": oid}})
    def get(self, url, headers=None, params=None, timeout=None):
        o = self.orders[url.rsplit("/", 1)[-1]]
        return _TossResp({"result": {"status": "FILLED", "quantity": o["quantity"], "execution": {
            "filledQuantity": o["quantity"], "averageFilledPrice": o.get("price") or "200"}}})


def _toss_broker(fake):
    class Toss(bk.RoutedBroker):
        def __init__(self, **kw):
            bk.PaperBroker.__init__(self, **kw)
            self.venues = {}
            for market, cls in (("KR", bk.TossKRVenue), ("US", bk.TossVenue)):
                v = cls()
                v.session, v._seq, v.token, v.CONFIRM_WAIT = fake, "7", (lambda: "t"), 0
                self.venues[market] = v
            self.blocked, self.mode = {}, "routed:toss"
    return Toss.fresh(10_000_000)


def mixed_fractional_sell_sends_whole_shares_first():
    """3.4주 매도는 정수 3주(지정가)와 0.4주(시장가)로 나눠 보낸다.

    소수점 매도는 미국 정규장 마감 1시간 전까지만 받는다. 한 주문으로 보내면 그 밖의
    시간에는 3주까지 통째로 거부되어 손절이 안 된다.
    """
    def outside_hours(body):
        if body["orderType"] == "MARKET" and body.get("quantity") and "." in body["quantity"]:
            return "fractional-quantity-outside-regular-hours"
    saved = C.LIVE_TRADING
    try:
        C.LIVE_TRADING = True
        for refuse, left in ((outside_hours, 0.4), (lambda body: None, 0.0)):
            fake = _FakeToss(refuse)
            b = _toss_broker(fake)
            b.positions["NVDA"] = bk.Position("NVDA", "AGGRESSIVE", 3.4, 210.0)
            fill = b.sell("NVDA", 3.4, 200.0)
            first = list(fake.orders.values())[0]
            assert first["orderType"] == "LIMIT" and first["quantity"] == "3", \
                f"정수 부분을 지정가로 먼저 안 보냈다: {first}"
            held = b.positions["NVDA"].qty if "NVDA" in b.positions else 0.0
            assert abs(held - left) < 1e-9, f"남은 보유가 틀렸다: {held} (기대 {left})"
            if left:
                assert fill["qty"] == 3 and fill["remainder"]["status"] == "REJECTED", fill
                assert "outside-regular-hours" in fill["remainder"]["reason"], fill["remainder"]
            else:
                second = list(fake.orders.values())[1]
                assert second["orderType"] == "MARKET" and second["quantity"] == "0.400000", second
                assert abs(fill["qty"] - 3.4) < 1e-9, f"체결 기록이 0.4주를 빠뜨렸다: {fill}"
    finally:
        C.LIVE_TRADING = saved


def app_only_setting_rejection_says_what_to_do():
    """국내 거래소 설정이 '통합'이 아니면 API 국내 주문이 전부 거부된다. 앱에서만 바꿀 수 있다.

    원문 JSON 대신 할 일을 맨 앞에 적는다 — 대시보드는 앞 120자, 텔레그램은 첫 문장만 보여 준다.
    """
    saved = C.LIVE_TRADING
    try:
        C.LIVE_TRADING = True
        b = _toss_broker(_FakeToss(lambda body: "investor-exchange-not-integrated"))
        try:
            b.buy("005930", "STABLE", 3, 70_000)
        except bk.Rejected as exc:
            why = str(exc)
        else:
            raise AssertionError("거부됐는데 주문이 나간 것으로 처리했다")
        assert why.startswith("토스 앱에서 국내주식 거래소 설정을 '통합'으로"), why
        assert "investor-exchange-not-integrated" in why, "원래 오류 코드가 사라졌다"
        rec = {"status": "REJECTED", "action": "BUY", "symbol": "005930", "quantity": 3,
               "price": 70_000, "reason_rejected": why}
        from . import telegram as T
        assert "'통합'으로" in T._decision_text(rec), "텔레그램 알림에 안내가 안 뜬다"
        assert not b.positions, "거부된 주문이 장부에 들어갔다"
    finally:
        C.LIVE_TRADING = saved


def intraday_flow_is_measured_from_two_hours_ago():
    """브레인이 장중 흐름을 본다. 기준은 시가가 아니라 N분 전 — 오늘 정규장 1분봉 안에서만 잰다.

    토스 분봉에는 프리마켓·전날 봉도 섞여 온다. 그걸로 재면 밤사이 갭이 장중 추세로 보인다.
    """
    from datetime import datetime as _dt, timedelta as _td
    span = {"startTime": "2026-03-25T09:00:00+09:00", "endTime": "2026-03-25T15:30:00+09:00"}
    cal = {"result": {"today": {"date": "2026-03-25", "integrated": {"regularMarket": span}}}}

    def bars_until(end):
        out, t = [], end
        for _ in range(200):                     # 토스는 최신→과거, 최대 200개
            session = t > _dt.fromisoformat(span["startTime"])
            i = int((t - _dt.fromisoformat(span["startTime"])).total_seconds() // 60) - 1
            out.append({"timestamp": t.isoformat(),
                        "closePrice": str(1000 + i if session else 5000)})   # 프리마켓은 엉뚱한 값
            t -= _td(minutes=1)
        return {"result": {"candles": out}}

    class Feed(data.TossFeed):
        def _get(self, path, **params):
            if "market-calendar" in path:
                return cal
            assert params.get("interval") == "1m", params
            return bars_until(now)

    saved = data.datetime
    try:
        for when, want_2h, want_30m in (("2026-03-25T11:30", 11.66, 2.68),
                                        ("2026-03-25T10:00", None, 2.92)):
            now = _dt.fromisoformat(when + ":00+09:00")
            class Frozen(_dt):
                @classmethod
                def now(cls, tz=None): return now.astimezone(tz) if tz else now
            data.datetime = Frozen
            bars = Feed().session_bars("005930")
            assert bars and all(_dt.fromisoformat(b["date"]) > _dt.fromisoformat(span["startTime"])
                                for b in bars), "정규장 전 봉이 섞였다"
            got = data.intraday(bars)
            assert got["chg_2h_pct"] == want_2h, f"{when} 2시간 전 대비: {got}"
            assert got["chg_30m_pct"] == want_30m, f"{when} 30분 전 대비: {got}"
        now = _dt.fromisoformat("2026-03-25T16:00:00+09:00")
        assert Feed().session_bars("005930") == [], "장이 닫혔는데 분봉을 오늘 흐름으로 냈다"
    finally:
        data.datetime = saved

    class Synthetic(data.SyntheticFeed):
        def session_bars(self, symbol):
            return [{"date": "2026-03-25T09:01:00+09:00", "close": 100.0},
                    {"date": "2026-03-25T11:01:00+09:00", "close": 110.0}]
    pack = data.observe(Synthetic(), C.UNIVERSE[:2], with_news=False)
    assert pack[0]["intraday"]["chg_2h_pct"] == 10.0, pack[0].get("intraday")
    assert "intraday" not in data.observe(data.SyntheticFeed(), C.UNIVERSE[:1], with_news=False)[0], \
        "분봉이 없는 피드(백테스트)에 장중 값을 지어냈다"

    flow = data.intraday_breadth([
        {"symbol": "005930", "market": "KR", "intraday": {"chg_2h_pct": 3.0}},
        {"symbol": "000660", "market": "KR", "intraday": {"chg_2h_pct": -1.0}},
        {"symbol": "035420", "market": "KR", "intraday": {"chg_2h_pct": None}},
        {"symbol": "AAPL", "market": "US", "intraday": {"chg_2h_pct": 0.5}},
        {"symbol": "MSFT", "market": "US"}])
    assert flow == {"KR": {"symbols": 2, "avg_chg_2h_pct": 1.0, "up": 1, "down": 1},
                    "US": {"symbols": 1, "avg_chg_2h_pct": 0.5, "up": 1, "down": 0}}, flow
    prompt = brain._prompt({"positions": []}, pack, [])
    assert "장중 흐름" in prompt and '"avg_chg_2h_pct"' in prompt, "묶음 흐름이 브레인에 안 간다"
    assert "장중 흐름" not in brain._prompt({"positions": []}, [], []), "분봉이 없는데 흐름 칸을 만들었다"


def held_positions_carry_why_they_were_bought():
    """살 때 '틀렸다고 볼 조건'을 적게 하고, 들고 있는 동안 매 사이클 그 조건을 다시 보여 준다.

    LLM 은 처음 낸 '사라'를 '팔라'로 바꾸려면 훨씬 많은 반대 근거를 요구한다(보유 편향).
    '팔까?' 대신 '산 이유가 깨졌나?'를 보게 한다 — 무엇을 할지는 여전히 brain 이 정한다.
    """
    item = brain.DECISION_SCHEMA["properties"]["decisions"]["items"]
    assert "invalidation" in item["properties"] and "invalidation" in item["required"], \
        "판단 양식에 '틀렸다고 볼 조건' 칸이 없다"
    sym = C.UNIVERSE[0]
    seen = []

    def fake(snapshot, observations, history=None, **kw):
        seen.append(snapshot)
        qty, why = ((1, "수주 취소 공시가 나오면") if len(seen) == 1 else
                    (10 ** 9, "거부될 매수의 조건"))       # 두 번째는 한도 초과로 거부된다
        return {"brain": "claude-test", "market_view": "", "watchlist": [], "lesson": "",
                "decisions": [{"symbol": sym, "action": "BUY", "sleeve": "STABLE", "quantity": qty,
                               "confidence": 0.6, "reason": "HBM 수주", "invalidation": why}]}

    saved, saved_research = brain.decide, C.RESEARCH
    try:
        with tempfile.TemporaryDirectory() as tmp:
            C.RESEARCH = Path(tmp)                 # 다른 점검이 남긴 매수 기록과 섞이지 않게
            brain.decide = fake
            feed, b = data.SyntheticFeed(), bk.PaperBroker.fresh(10_000_000)
            for _ in range(3):
                loop.cycle(b, feed, with_news=False)
            first = journal.read("decisions")[0]
    finally:
        brain.decide, C.RESEARCH = saved, saved_research
    assert first.get("invalidation") == "수주 취소 공시가 나오면", "매수 기록에 틀렸다고 볼 조건이 안 남았다"
    assert not seen[0]["positions"], "검사 전제: 처음에는 보유가 없어야 한다"
    for snap in seen[1:]:
        pos = next(p for p in snap["positions"] if p["symbol"] == sym)
        assert pos.get("wrong_if") == "수주 취소 공시가 나오면", f"보유에 산 이유가 안 붙었다: {pos}"
        assert pos.get("bought_because") == "HBM 수주", pos


def jev_only_records_and_never_trades():
    """JEV 는 지금 기록만 한다 (사용자 결정). 보유마다 '지금 팔까, 들고 갈까'를 묻고 답과 가격만 남긴다.

    주식에서 검증된 적 없는 모델이다. 기록으로 30분 뒤 가격을 맞히는지 본 뒤에야 매도 타이밍에 쓴다.
    """
    from . import jev
    sent = []

    class Resp:
        status_code = 200
        def raise_for_status(self): pass
        def json(self):
            return {"model": "jev-1.14.0", "usage": {"input_tokens": 900},
                    "answers": {"005930": {"type": "choice", "choice": "sell", "confidence": 0.4,
                                           "probabilities": {"sell": 0.7, "keep": 0.3}}}}

    def post(url, json=None, headers=None, timeout=None):
        sent.append({"url": url, "body": json, "auth": (headers or {}).get("Authorization"),
                     "timeout": timeout})
        return Resp()

    class Feed(data.SyntheticFeed):
        def session_bars(self, symbol):
            return [{"date": "2026-03-25T09:01:00+09:00", "close": 70_000.0},
                    {"date": "2026-03-25T11:01:00+09:00", "close": 71_400.0}]

    b = bk.PaperBroker.fresh(10_000_000)
    b.buy("005930", "STABLE", 10, 70_000)
    snap = b.snapshot({"005930": 71_400})
    snap["positions"][0].update(bought_because="HBM 수주", wrong_if="수주 취소 공시")
    saved_key, saved_post, saved_research = C.TYPESAFE_API_KEY, jev.requests.post, C.RESEARCH
    try:
        with tempfile.TemporaryDirectory() as tmp:
            C.RESEARCH = Path(tmp)
            jev.requests.post = post
            C.TYPESAFE_API_KEY = ""
            assert jev.shadow(snap, Feed(), {"005930": 71_400}) == [] and not sent, "키 없이 JEV 를 불렀다"
            C.TYPESAFE_API_KEY = "ts-test"
            assert jev.shadow(snap, data.SyntheticFeed(), {"005930": 71_400}) == [] and not sent, \
                "실시세가 아닌 합성 시장으로 JEV 를 불렀다"
            out = jev.shadow(snap, Feed(), {"005930": 71_400})
            rows = journal.read("jev")

            def late(*a, **k):
                raise jev.requests.Timeout("late")
            jev.requests.post = late                 # 감시 중 실패해도 감시는 계속 간다
            loop._jev_shadow(b, Feed(), {"005930": 71_400})
            loop._jev_shadow(b, Feed(), {"005930": 71_400})
            failed = [r for r in journal.read("incidents") if r.get("kind") == "jev_failed"]
            assert len(failed) == 1, f"같은 실패를 매분 쌓는다: {len(failed)}건"
    finally:
        C.TYPESAFE_API_KEY, jev.requests.post, C.RESEARCH = saved_key, saved_post, saved_research

    assert len(sent) == 1 and sent[0]["url"] == "https://api.typesafe.ai/v1/systemone", sent
    assert sent[0]["auth"] == "Bearer ts-test" and sent[0]["timeout"] <= 5, "늦은 답을 오래 기다린다"
    body = sent[0]["body"]
    assert set(body["questions"]) == {"005930"}, "보유가 아닌 종목까지 물었다"
    q = body["questions"]["005930"]
    assert q["type"] == "choice" and set(q["criteria"]) == {"sell", "keep"}, q
    held = body["state"]["holdings"]["005930"]
    assert held["pnl_pct"] == 2.0 and held["intraday"]["chg_2h_pct"] == 2.0, held
    assert held["wrong_if"] == "수주 취소 공시", "산 이유를 JEV 에게 안 보여 준다"
    assert out == rows and rows[0]["p_sell"] == 0.7 and rows[0]["price"] == 71_400, rows
    assert rows[0]["model"] == "jev-1.14.0", "어느 JEV 판이 답했는지 안 남겼다"
    assert b.positions["005930"].qty == 10, "기록 전용인데 보유가 바뀌었다"

    # 채점: 매도 확률 구간마다 30분 뒤 실제 등락. 30분 뒤 기록이 없으면(밤사이·매도) 세지 않는다.
    t = lambda m: f"2026-03-25T{9 + m // 60:02d}:{m % 60:02d}:00"
    rec = lambda m, p, ps: {"ts": t(m), "symbol": "005930", "price": p, "p_sell": ps}
    report = jev.report([rec(0, 100, 0.8), rec(10, 100, 0.2), rec(30, 98, 0.5), rec(40, 103, 0.5)])
    assert report["sell>=0.6"] == {"n": 1, "avg_fwd_pct": -2.0, "fell": 1}, report
    assert report["sell<0.4"] == {"n": 1, "avg_fwd_pct": 3.0, "fell": 0}, report
    assert report["0.4~0.6"]["n"] == 0, "30분 뒤 기록이 없는 답을 셌다"


CHECKS = [
    ("6:4 슬리브 현금은 섞이지 않는다", sleeves_are_separate),
    ("한 종목 20% 상한이 지켜진다", position_cap_holds),
    ("슬리브 현금을 넘겨 못 산다", cannot_spend_more_than_sleeve_cash),
    ("국내·해외 자본은 각각 50%를 못 넘는다", market_cap_is_half_each),
    ("사고·팔고·재매수가 자유롭다", buy_sell_rebuy_is_free),
    ("해외는 소수점 주식이 산다", fractional_shares_survive_the_round_trip),
    ("소수점 매수는 금액으로 나간다", fractional_buy_goes_out_as_amount),
    ("일일 손실 킬스위치가 랩을 세운다", kill_switch_halts_trading),
    ("집행 불가능한 판단은 걸러진다", validate_rejects_impossible_orders),
    ("관측 팩에 매매 신호가 없다", observations_carry_no_signal),
    ("평가 지표가 변동성을 벌준다", score_punishes_volatility),
    ("정책의 사람 경계는 못 바꾼다", policy_guardrails_are_protected),
    ("백테스트가 키 없이 돈다", backtest_runs_headless),
    ("재시작해도 계좌가 남는다", state_survives_a_restart),
    ("스텁 기록은 학습에 안 쓰인다", stub_records_never_feed_learning),
    ("손절 -15% 는 넘을 수 없다", stop_loss_is_a_boundary_not_a_suggestion),
    ("사기·팔기·보유가 전부 가능하다", buy_sell_hold_are_all_reachable),
    ("벤치마크 없이 초과수익을 안 지어낸다", benchmark_refuses_to_invent_alpha),
    ("이식한 지표 계산이 안 깨졌다", ported_indicators_still_compute_correctly),
    ("퀀트는 측정만 하고 판단 안 한다", quant_measures_but_never_decides),
    ("국내 주문가를 호가단위에 맞춘다", kr_orders_snap_to_tick_before_sending),
    ("매매 기록에 구멍이 없다", every_trade_is_fully_recorded),
    ("알림은 보내기만 한다", telegram_notifies_but_never_orders),
    ("체결이 장부에서 사라지지 않는다", ledger_survives_a_crash_mid_cycle),
    ("텔레그램 명령은 주문을 못 낸다", telegram_commands_cannot_place_orders),
    ("주문이 시장별 창구로 갈린다", orders_route_by_market),
    ("죽은 뉴스 피드를 조용히 안 넘긴다", news_reports_dead_feeds_instead_of_going_quiet),
    ("시작 버튼이 실주문을 못 켠다", start_button_cannot_turn_on_live_trading),
    ("토스 경로가 전부 문서에 있다", every_toss_path_exists_in_the_docs),
    ("시세가 가진 키를 따라간다", feeds_follow_the_keys_you_have),
    ("섹터는 사람이 안 넣는다", sector_comes_from_data_not_from_a_human),
    (".env 키가 실제로 읽힌다", env_file_actually_reaches_config),
    ("LLM 키 없어도 규칙으로 매매한다", no_llm_key_still_trades_on_rules),
    ("미체결이 보유가 되지 않는다", unfilled_order_does_not_become_a_holding),
    ("동기화가 없는 당일 손실을 안 지어낸다", synced_account_does_not_invent_a_daily_loss),
    ("정책을 안 읽은 재생은 정책을 승격 못 한다", policy_blind_replay_cannot_promote_a_policy),
    ("손절 뒤 스냅샷을 다시 떠서 넘긴다", stop_loss_refreshes_the_snapshot_it_hands_to_brain),
    ("CLI 를 이름만으로 띄우지 않는다", cli_is_spawned_by_resolved_path),
    ("Claude 한도 초과 시 Codex가 이어받는다", claude_limit_falls_back_to_codex),
    ("장 마감 판정이 추측을 안 한다", market_gate_knows_when_it_is_guessing),
    ("모의투자는 실주문을 안 낸다", paper_never_trades_on_real_orders),
    ("토스 토큰을 프로세스끼리 안 뺏는다", toss_token_is_shared_not_fought_over),
    ("토스 키만으로 국내·해외가 다 나간다", toss_alone_trades_both_markets),
    ("토스 체결은 원장에서 읽는다", toss_fills_are_read_from_the_ledger),
    ("토스로 국장·미장 매수·매도가 끝까지 간다", toss_buys_and_sells_both_markets),
    ("감시가 닫힌 시장 보유를 안 잰다", watch_ignores_holdings_in_a_closed_market),
    ("감시는 체결 한 건에 반응하고 끊기면 다시 붙는다", watch_reacts_on_every_trade_tick),
    ("국장·미장 모두 정규장에만 돈다", markets_trade_only_in_regular_sessions),
    ("주문 현황이 토스 원장 그대로다", toss_orders_screen_shows_the_ledger),
    ("3.4주 매도는 정수 3주를 먼저 판다", mixed_fractional_sell_sends_whole_shares_first),
    ("앱 설정 때문에 거부되면 할 일을 알린다", app_only_setting_rejection_says_what_to_do),
    ("장중 흐름은 오늘 정규장 1분봉, N분 전 대비로 잰다", intraday_flow_is_measured_from_two_hours_ago),
    ("보유마다 산 이유와 틀렸다고 볼 조건이 붙어 간다", held_positions_carry_why_they_were_bought),
    ("JEV 는 기록만 하고 주문을 안 낸다", jev_only_records_and_never_trades),
]


def main() -> int:
    print(f"[selfcheck] brain={C.brain_backend()} "
          f"broker={'toss' if C.have_broker_keys() else 'paper'}")
    # 점검은 가짜 손절과 가짜 킬스위치를 일부러 일으킨다. 그게 실제 연구 기록에 남거나
    # 텔레그램으로 나가면, 그 다음부터 무엇이 진짜 매매였는지 구분할 수 없다.
    # 기록은 랩의 유일한 증인이다 — 점검이 증인을 오염시키면 안 된다.
    saved_research, saved_token = C.RESEARCH, C.TELEGRAM_TOKEN
    try:
        with tempfile.TemporaryDirectory() as tmp:
            C.RESEARCH = Path(tmp)
            C.TELEGRAM_TOKEN = ""       # 점검 중에는 알림을 보내지 않는다
            # 쓰기는 격리하되, 읽기 전용 참조 문서는 따라와야 한다.
            doc = saved_research / "toss_openapi_reference.md"
            if doc.exists():
                (C.RESEARCH / doc.name).write_text(doc.read_text(encoding="utf-8"),
                                                   encoding="utf-8")
            failed = sum(0 if check(n, f) else 1 for n, f in CHECKS)
    finally:
        C.RESEARCH, C.TELEGRAM_TOKEN = saved_research, saved_token
    print(f"[selfcheck] {len(CHECKS) - failed}/{len(CHECKS)} 통과")
    return 1 if failed else 0



# ---------- 멀티 타임프레임 / 워크포워드 ----------

def _fake_frames():
    import pandas as pd
    h = pd.date_range("2026-01-01 09:00", periods=24, freq="1h", tz="UTC")
    d = pd.date_range("2026-01-01", periods=10, freq="1D", tz="UTC")
    hourly = pd.DataFrame({"ticker": "TEST", "ts": h, "open": range(1, 25),
                           "high": range(2, 26), "low": range(0, 24),
                           "close": range(1, 25), "volume": [100.0] * 24})
    daily = pd.DataFrame({"ticker": "TEST", "ts": d, "open": range(1, 11),
                          "high": range(2, 12), "low": range(0, 10),
                          "close": range(1, 11), "volume": [100.0] * 10})
    return hourly, daily


def feed_never_shows_the_future():
    from . import history
    hourly, daily = _fake_frames()
    feed = history.HistoryFeed.from_frames({"1h": hourly, "1d": daily})
    feed.cursor = 3                      # 시계는 4번째 일봉에 있다
    for tf, df in (("1d", daily), ("1h", hourly)):
        got = feed.bars("TEST", tf, 100)
        assert not got.empty, f"{tf} 봉이 비었다"
        assert got["ts"].max() <= feed.now, f"{tf} 에서 미래 봉이 새어나왔다: {got['ts'].max()} > {feed.now}"
    assert len(feed.bars("TEST", "1d", 100)) == 4, "일봉 개수가 시계와 안 맞는다"


def resample_4h_aggregates_correctly():
    from . import history
    hourly, _ = _fake_frames()
    bars = history.resample_4h(hourly)
    assert not bars.empty and len(bars) < len(hourly), "4시간봉이 1시간봉보다 안 줄었다"
    first = bars.iloc[0]
    assert first["high"] >= first["low"], "4시간봉 고가가 저가보다 낮다"
    assert bars["ts"].is_monotonic_increasing, "4시간봉 시간이 뒤죽박죽이다"
    assert bars["volume"].sum() == hourly["volume"].sum(), "리샘플에서 거래량이 샜다"


def missing_timeframe_is_reported_not_faked():
    import pandas as pd
    from . import history
    hourly, daily = _fake_frames()
    feed = history.HistoryFeed.from_frames(
        {"1d": daily, "1h": hourly,
         "15m": pd.DataFrame(columns=["ticker", "ts", "open", "high", "low", "close", "volume"])})
    feed.cursor = 5
    pack = history.observe_mtf(feed, ["TEST"], ["1d", "1h", "15m"])
    tfs = pack[0]["timeframes"]
    assert tfs["15m"]["status"] == "unavailable", "없는 타임프레임이 있는 척했다"
    assert "closes" not in tfs["15m"], "없는 타임프레임에 값이 채워졌다"
    assert tfs["1d"]["status"] == "ok" and tfs["1h"]["status"] == "ok"


def walkforward_segments_do_not_overlap():
    import pandas as pd
    from . import history, walkforward
    _, daily = _fake_frames()
    long_daily = pd.DataFrame({
        "ticker": "TEST",
        "ts": pd.date_range("2020-01-01", periods=1800, freq="1D", tz="UTC"),
        "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.0, "volume": 100.0})
    feed = history.HistoryFeed.from_frames({"1d": long_daily})
    plan = walkforward.split(feed, 3, 1, 1)
    tr, bl, lv = (plan["bounds"][k] for k in ("train", "blind", "live"))
    assert tr[1] <= bl[0] and bl[1] <= lv[0], f"구간이 겹친다: {tr} {bl} {lv}"
    assert tr[0] < tr[1] < lv[1], "구간 순서가 시간순이 아니다"
    assert plan["want_days"] == int(5 * 365.25)
    short = walkforward.split(history.HistoryFeed.from_frames({"1d": daily}), 3, 1, 1)
    assert not short["sufficient"] and short["shortfall_days"] > 0, "데이터 부족을 못 잡았다"


def second_market_does_not_erase_the_first():
    """국장 받고 미장 받으면 국장이 날아가던 문제를 다시 만들지 않는다."""
    import tempfile, pandas as pd
    from . import download
    def frame(tk):
        return pd.DataFrame({"ticker": tk, "ts": pd.date_range("2026-01-01", periods=3, freq="1D", tz="UTC"),
                             "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.0, "volume": 10.0})
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "bars_1d.parquet"
        download.merge_save(frame("005930.KS"), path, verbose=False)
        merged = download.merge_save(frame("AAPL"), path, verbose=False)
        assert set(merged["ticker"]) == {"005930.KS", "AAPL"}, f"시장이 덮어써졌다: {set(merged['ticker'])}"
        again = download.merge_save(frame("AAPL"), path, verbose=False)
        assert len(again) == 6, f"같은 종목 재수신이 중복을 만들었다: {len(again)}행"


CHECKS += [
    ("피드가 미래 봉을 안 보여준다", feed_never_shows_the_future),
    ("4시간봉 리샘플이 맞다", resample_4h_aggregates_correctly),
    ("없는 타임프레임은 대체 안 한다", missing_timeframe_is_reported_not_faked),
    ("워크포워드 구간이 안 겹친다", walkforward_segments_do_not_overlap),
    ("두 번째 시장이 첫 시장을 안 지운다", second_market_does_not_erase_the_first),
]


if __name__ == "__main__":
    sys.exit(main())
