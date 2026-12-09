"""주문 집행 계층. 6:4 슬리브 회계는 여기서만 강제된다.

PaperBroker   — 키 없이 도는 모의 계좌 (자체 장부)
RoutedBroker  — 회계는 PaperBroker 그대로, 주문만 시장별 창구로 내려보낸다

    국내 (6자리 코드) → KiwoomVenue  (KIWOOM_MODE=demo 면 모의투자, 돈 안 걸림)
    해외 (영문 티커)  → TossVenue    (모의투자 서버 없음 — AI_TRADER_LIVE=1 필요)

한 포트폴리오가 두 시장을 같이 담으므로 창구는 종목마다 갈린다.
매수·매도·보유 중 무엇을 할지는 brain 이 정한다. 브로커는 "할 수 있나"만 답한다.
"""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_DOWN
try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

import requests

from . import config as C

TOSS_TOKEN_CACHE = C.LAB / "toss_token.json"
TOSS_TOKEN_LOCK = C.LAB / "toss_token.lock"

FEE_RATE = 0.00015  # 위탁수수료 근사
TAX_RATE = 0.0018   # 매도 시 거래세 근사

# 국내(KRX)에는 소수점 주식이 없다. 토스 해외주식은 소수점 6자리까지 쓴다.
# 한 장부가 두 시장을 담으므로 정밀도도 종목마다 갈린다.
US_QTY_DECIMALS = 6
QTY_EPSILON = 10 ** -(US_QTY_DECIMALS + 3)  # float 비교용. 이보다 작으면 0 으로 본다


def base_price(symbol: str, price: float) -> float:
    """원화 기준 장부 가격. 해외 가격은 설정된 USD/KRW로 환산한다."""
    return float(price) if C.market_of(symbol) == "KR" else float(price) * C.USD_KRW


def round_qty(symbol: str, qty: float) -> float:
    """시장이 허용하는 최소 단위로 **내림**한다. 올림하면 없는 돈을 쓴다."""
    try:
        value = Decimal(str(qty))
    except (InvalidOperation, TypeError, ValueError):
        return 0.0
    if not value.is_finite() or value <= 0:
        return 0.0
    if C.market_of(symbol) == "KR":
        return float(value.to_integral_value(rounding=ROUND_DOWN))
    quantum = Decimal(1).scaleb(-US_QTY_DECIMALS)
    return float(value.quantize(quantum, rounding=ROUND_DOWN))


def _usd_amount(qty: float, price: float) -> str:
    """소수점 매수 금액을 센트 단위로 내린다. 반올림으로 예산을 넘기지 않는다."""
    amount = Decimal(str(qty)) * Decimal(str(price))
    return format(amount.quantize(Decimal("0.01"), rounding=ROUND_DOWN), "f")


def _us_limit_price(price: float) -> str:
    """토스 미국주식 지정가: $1 이상 2자리, 미만 4자리에서 내림."""
    value = Decimal(str(price))
    quantum = Decimal("0.01") if value >= 1 else Decimal("0.0001")
    return format(value.quantize(quantum, rounding=ROUND_DOWN), "f")


class Rejected(Exception):
    """주문이 가드레일이나 잔고에 막혔다. 랩은 멈추지 않고 다음 판단으로 넘어간다."""


@dataclass
class Position:
    symbol: str
    sleeve: str
    qty: float  # 해외는 소수점 주식이 있다 (NVDA 0.113154주)
    avg: float
    # 부분 익절을 이미 했는가. 한 번만 판다 — 안 그러면 +10% 위에 있는 동안 매 사이클 30%씩 깎인다.
    # shortcut: 익절 뒤 추가 매수해도 다시 켜지지 않는다. 물타기 후 재익절이 필요해지면 그때 리셋한다.
    trimmed: bool = False

    def value(self, price: float) -> float:
        return self.qty * base_price(self.symbol, price)

    def pnl_pct(self, price: float) -> float:
        return 0.0 if self.avg <= 0 else (price - self.avg) / self.avg * 100


@dataclass
class PaperBroker:
    cash: dict[str, float] = field(default_factory=dict)
    positions: dict[str, Position] = field(default_factory=dict)
    realized: dict[str, float] = field(default_factory=dict)
    day: str = ""
    day_num: int = 0
    day_start_equity: float = 0.0
    # 기준자산을 '실계좌를 보고' 세운 거래일. 비어 있으면 아직 설정값으로만 세운 것이다.
    baseline_day: str = ""
    halted: bool = False
    # 손절 후 재진입 쿨다운 만료 거래일 번호 ({symbol: until_day_num}). 장부에 영속된다.
    sl_cooldown: dict[str, int] = field(default_factory=dict)
    fills: list[dict] = field(default_factory=list)

    mode = "paper"

    # ---------- 생성/영속 ----------
    @classmethod
    def fresh(cls, start_cash: float | None = None) -> "PaperBroker":
        cash_total = C.START_CASH if start_cash is None else start_cash
        b = cls(
            cash={k: cash_total * w for k, w in C.SLEEVES.items()},
            realized={k: 0.0 for k in C.SLEEVES},
            day=date.today().isoformat(),
            day_start_equity=cash_total,
        )
        return b

    @classmethod
    def load(cls, path=None) -> "PaperBroker":
        path = path or C.STATE
        if not path.exists():
            return cls.fresh()
        raw = json.loads(path.read_text())
        b = cls(
            cash=raw["cash"],
            positions={s: Position(**p) for s, p in raw["positions"].items()},
            realized=raw["realized"],
            day=raw["day"],
            day_num=int(raw.get("day_num", 0)),
            day_start_equity=raw["day_start_equity"],
            baseline_day=raw.get("baseline_day", ""),
            halted=raw.get("halted", False),
            sl_cooldown={k: int(v) for k, v in (raw.get("sl_cooldown") or {}).items()},
        )
        return b

    def save(self, path=None) -> None:
        """장부를 디스크에 남긴다. 쓰다가 죽어도 반쪽 파일이 남지 않게 바꿔 끼운다.

        write_text 로 덮어쓰다 프로세스가 죽으면 JSON 이 잘린 채 남고, 다음 실행의
        load() 가 거기서 터진다 — 현금도 보유도 통째로 사라진다. 임시 파일에 다 쓴 뒤
        이름만 바꾸면 파일은 항상 '이전 것' 아니면 '새 것' 둘 중 하나다.
        """
        path = path or C.STATE
        path.parent.mkdir(parents=True, exist_ok=True)
        body = json.dumps({
            "cash": self.cash,
            "positions": {s: vars(p) for s, p in self.positions.items()},
            "realized": self.realized,
            "day": self.day,
            "day_num": self.day_num,
            "day_start_equity": self.day_start_equity,
            "baseline_day": self.baseline_day,
            "halted": self.halted,
            "sl_cooldown": self.sl_cooldown,
        }, ensure_ascii=False, indent=2)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, path)

    # ---------- 조회 ----------
    def equity(self, prices: dict[str, float]) -> float:
        held = sum(p.value(prices.get(s, p.avg)) for s, p in self.positions.items())
        return sum(self.cash.values()) + held

    def sleeve_equity(self, sleeve: str, prices: dict[str, float]) -> float:
        held = sum(p.value(prices.get(s, p.avg))
                   for s, p in self.positions.items() if p.sleeve == sleeve)
        return self.cash.get(sleeve, 0.0) + held

    def snapshot(self, prices: dict[str, float]) -> dict:
        market_values = {m: round(sum(p.value(prices.get(s, p.avg))
                                            for s, p in self.positions.items()
                                            if C.market_of(s) == m))
                         for m in C.MARKETS}
        total = self.equity(prices)
        return {
            "mode": self.mode,
            "halted": self.halted,
            "sl_cooldown": sorted(s for s, until in self.sl_cooldown.items() if self.day_num < until),
            "equity": round(self.equity(prices)),
            "day_start_equity": round(self.day_start_equity),
            "day_return_pct": round(self.day_return_pct(prices), 3),
            "base_currency": "KRW", "usd_krw": C.USD_KRW,
            "market_allocation": {
                m: {"max_weight": C.MARKET_WEIGHTS[m], "value": market_values[m],
                    "weight": round(market_values[m] / total, 4) if total else 0}
                for m in C.MARKETS},
            "sleeves": {
                k: {
                    "target_weight": C.SLEEVES[k],
                    "cash": round(self.cash.get(k, 0.0)),
                    "equity": round(self.sleeve_equity(k, prices)),
                    "realized_pnl": round(self.realized.get(k, 0.0)),
                } for k in C.SLEEVES
            },
            "positions": [
                {
                    "symbol": s, "sleeve": p.sleeve, "qty": p.qty,
                    "avg_price": round(p.avg, 2),
                    "last_price": round(prices.get(s, p.avg), 2),
                    "unrealized_pct": round(p.pnl_pct(prices.get(s, p.avg)), 2),
                    "value": round(p.value(prices.get(s, p.avg))),
                } for s, p in sorted(self.positions.items())
            ],
        }

    def day_return_pct(self, prices: dict[str, float]) -> float:
        if self.day_start_equity <= 0:
            return 0.0
        return (self.equity(prices) - self.day_start_equity) / self.day_start_equity * 100

    def adopt_account_baseline(self, equity: float) -> bool:
        """실계좌에서 알게 된 자산을 당일 기준자산으로 채택한다. 세웠으면 True.

        fresh() 의 기준자산은 C.START_CASH 라는 설정값이고 실계좌와 무관하다 —
        1,000 만으로 출발한 장부가 500 만 계좌를 처음 보면 거래 한 건 없이 당일
        -50% 가 되어 킬스위치가 내려갔다. 반대로 같은 날 재시작이 기준을 다시
        세우면 그날 쌓인 손실이 0 으로 지워진다. 그래서 '그날 한 번만' 세운다.
        """
        today = date.today().isoformat()
        if self.day_start_equity > 0 and self.baseline_day == today:
            return False
        self.day_start_equity = equity
        self.baseline_day = today
        return True

    def roll_day(self, prices: dict[str, float], today: str | None = None) -> bool:
        """날짜가 바뀌면 당일 기준자산과 킬스위치를 리셋한다."""
        today = today or date.today().isoformat()
        if today == self.day:
            return False
        self.day = today
        self.day_num += 1
        self.sl_cooldown = {s: until for s, until in self.sl_cooldown.items() if self.day_num < until}
        self.day_start_equity = self.equity(prices)
        self.baseline_day = ""      # 새 거래일의 기준은 다음 계좌 동기화가 다시 세운다
        self.halted = False
        return True

    # ---------- 집행 ----------
    def buy(self, symbol: str, sleeve: str, qty: float, price: float) -> dict:
        if self.halted:
            raise Rejected("lab halted by daily loss kill-switch")
        if sleeve not in C.SLEEVES:
            raise Rejected(f"unknown sleeve {sleeve}")
        qty = round_qty(symbol, qty)  # 시장이 못 받는 단위는 여기서 잘라낸다
        if qty <= 0 or price <= 0:
            raise Rejected("qty/price must be positive")
        cost = qty * base_price(symbol, price) * (1 + FEE_RATE)
        if cost > self.cash.get(sleeve, 0.0):
            raise Rejected(f"insufficient {sleeve} cash: need {cost:.0f}, have {self.cash.get(sleeve, 0):.0f}")

        existing = self.positions.get(symbol)
        if existing and existing.sleeve != sleeve:
            raise Rejected(f"{symbol} already held in {existing.sleeve} sleeve")
        current_prices = {s: p.avg for s, p in self.positions.items()}
        current_prices[symbol] = price
        sleeve_eq = self.sleeve_equity(sleeve, current_prices)
        held_after = ((existing.value(price) if existing else 0.0)
                      + qty * base_price(symbol, price))
        if sleeve_eq > 0 and held_after / sleeve_eq > C.MAX_POSITION_PCT:
            raise Rejected(
                f"position cap: {symbol} would be {held_after / sleeve_eq:.1%} of {sleeve} "
                f"(max {C.MAX_POSITION_PCT:.0%})")
        market = C.market_of(symbol)
        total_eq = self.equity(current_prices)
        market_now = sum(p.value(current_prices.get(s, p.avg))
                         for s, p in self.positions.items() if C.market_of(s) == market)
        market_after = market_now + qty * base_price(symbol, price)
        if total_eq > 0 and market_after / total_eq > C.MARKET_WEIGHTS[market]:
            raise Rejected(f"market cap: {market} would be {market_after / total_eq:.1%} "
                           f"(max {C.MARKET_WEIGHTS[market]:.0%})")

        self.cash[sleeve] -= cost
        if existing:
            total = existing.qty + qty
            existing.avg = (existing.avg * existing.qty + price * qty) / total
            existing.qty = total
        else:
            self.positions[symbol] = Position(symbol, sleeve, qty, price)
        fill = {"side": "BUY", "symbol": symbol, "sleeve": sleeve, "qty": qty,
                "price": price, "cost": round(cost), "ts": time.time()}
        self.fills.append(fill)
        return fill

    def sell(self, symbol: str, qty: float, price: float) -> dict:
        pos = self.positions.get(symbol)
        if pos is None:
            raise Rejected(f"no position in {symbol}")
        # 보유량은 이미 시장 단위에 맞다. 요청만 자르고, 남은 전량 매도는 그대로 통과시킨다.
        qty = min(round_qty(symbol, qty), pos.qty)
        if qty <= 0 or price <= 0:
            raise Rejected("qty/price must be positive")
        gross = qty * base_price(symbol, price)
        tax = TAX_RATE if C.market_of(symbol) == "KR" else 0.0
        proceeds = gross * (1 - FEE_RATE - tax)
        realized = proceeds - base_price(symbol, pos.avg) * qty
        self.cash[pos.sleeve] += proceeds
        self.realized[pos.sleeve] = self.realized.get(pos.sleeve, 0.0) + realized
        pos.qty -= qty
        sleeve = pos.sleeve
        # float 뺄셈은 0 대신 1e-17 을 남긴다. 그걸 보유로 들고 있으면 재매수가 막힌다.
        if pos.qty < QTY_EPSILON:
            del self.positions[symbol]  # 전량 매도 → 언제든 재매수 가능
        fill = {"side": "SELL", "symbol": symbol, "sleeve": sleeve, "qty": qty,
                "price": price, "proceeds": round(proceeds),
                "realized_pnl": round(realized), "ts": time.time()}
        self.fills.append(fill)
        return fill

    def stop_loss_breaches(self, prices: dict[str, float]) -> list[dict]:
        """손절선을 넘긴 보유 종목. 판단이 아니라 경계다 — brain 에게 묻지 않는다.

        여기서 목록만 돌려주고 실제 매도는 호출부가 한다. 매도 자체가 실패할 수 있고
        (호가 없음·원장 거절), 그때도 랩은 서지 않고 기록만 남겨야 하기 때문이다.
        """
        out = []
        for sym, pos in self.positions.items():
            price = prices.get(sym)
            if not price or price <= 0:
                continue  # 가격을 모르면 손실도 모른다. 모른 채로 팔지 않는다.
            pnl = pos.pnl_pct(price)
            if pnl <= -abs(C.STOP_LOSS_PCT):
                out.append({"symbol": sym, "sleeve": pos.sleeve, "qty": pos.qty,
                            "price": price, "pnl_pct": round(pnl, 2)})
        return out

    def take_profit_hits(self, prices: dict[str, float]) -> list[dict]:
        """평가익이 처음 +TAKE_PROFIT_PCT 에 닿은 보유의 일부 매도 목록. 매도는 exit() 가 한다."""
        out = []
        for sym, pos in self.positions.items():
            price = prices.get(sym)
            if pos.trimmed or not price or price <= 0:
                continue
            pnl = pos.pnl_pct(price)
            if pnl < C.TAKE_PROFIT_PCT:
                continue
            qty = round_qty(sym, pos.qty * C.TAKE_PROFIT_FRACTION)
            # 국내 1~3주처럼 30% 가 0주로 내려가면 '일부'를 팔 수 없다 — 전량을 대신 팔지 않는다.
            if 0 < qty < pos.qty:
                out.append({"symbol": sym, "sleeve": pos.sleeve, "qty": qty, "price": price,
                            "pnl_pct": round(pnl, 2), "kind": "take_profit"})
        return out

    def guardrail_exits(self, prices: dict[str, float]) -> list[dict]:
        """사람이 정한 경계로 나가는 매도 전부: 손절(전량) + 부분 익절. brain 보다 먼저 돈다."""
        return ([{**h, "kind": "stop_loss"} for h in self.stop_loss_breaches(prices)]
                + self.take_profit_hits(prices))

    def exit(self, hit: dict) -> dict:
        """경계 매도 한 건. 익절·쿨다운은 실제로 체결된 뒤에만 기록한다 — 미체결이면 다음 사이클에 다시 걸린다."""
        fill = self.sell(hit["symbol"], hit["qty"], hit["price"])
        if float(fill.get("qty") or 0) > 0:
            if hit.get("kind") == "take_profit" and hit["symbol"] in self.positions:
                self.positions[hit["symbol"]].trimmed = True
            elif hit.get("kind") == "stop_loss" and C.STOP_LOSS_COOLDOWN_DAYS > 0:
                self.sl_cooldown[hit["symbol"]] = self.day_num + C.STOP_LOSS_COOLDOWN_DAYS
        return fill

    def check_kill_switch(self, prices: dict[str, float]) -> str | None:
        """당일 손실 한도를 처음 넘었을 때만 사유를 돌려준다(이미 정지 상태면 None — 알림 폭주 방지)."""
        if self.halted:
            return None
        if self.day_return_pct(prices) <= -abs(C.DAILY_LOSS_KILL_PCT * 100):
            self.halted = True
            return f"daily loss {self.day_return_pct(prices):.2f}% breached kill-switch"
        return None

# ---------------------------------------------------------------------------
# 주문 창구. 회계는 하지 않는다 — 주문을 내고 결과를 돌려줄 뿐이다.
# 국내(6자리) → 키움, 해외(영문 티커) → 토스.
# ---------------------------------------------------------------------------

def _num(v) -> float:
    """'+70,000' / '-1200' / None → float. 키움은 부호·콤마가 붙어 온다."""
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return abs(float(v))
    s = str(v).strip().replace(",", "").lstrip("+")
    try:
        return abs(float(s)) if s else 0.0
    except ValueError:
        return 0.0


def _first_list(body, *keys) -> list:
    """응답에서 목록이 들어 있는 첫 키. 증권사마다 감싸는 이름이 달라서 필요하다."""
    if isinstance(body, list):
        return body
    if not isinstance(body, dict):
        return []
    for k in keys:
        v = body.get(k)
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            inner = _first_list(v, *keys)
            if inner:
                return inner
    return []


def _avail(node: dict) -> float:
    """주문가능금액. 0 은 유효한 값이므로 예수금으로 대체하지 않는다.

    `ord_alow_amt or entr` 는 숫자 0 을 falsy 로 먹어 예수금을 주문가능금액으로
    승격시킨다 — 실제로 한 주도 못 사는 계좌를 살 수 있다고 본다. 문자열 '0' 일
    때는 truthy 라서 통과하므로, 같은 계좌가 응답 표기에 따라 다르게 동작했다.
    필드가 아예 없을 때만 예수금으로 물러난다.
    """
    v = node.get("ord_alow_amt")
    return _num(v if v is not None and str(v).strip() != "" else node.get("entr"))


class Venue:
    market = ""
    name = ""
    CAN_CONFIRM = False        # confirm() 이 원장에 실제로 물어보는 창구만 True

    def send(self, symbol: str, side: str, qty: float, price: float) -> dict:
        raise NotImplementedError

    def confirm(self, sent: dict, symbol: str, want_qty: float,
                want_price: float) -> dict:
        """주문이 실제로 얼마나, 얼마에 체결됐는지 원장에 물어본다.

        접수는 체결이 아니다. 창구가 확인을 지원하지 않으면 확인했다고 하지 않는다 —
        state='UNKNOWN' 으로 돌려주고, 장부를 얼마나 움직일지는 호출부가 정한다.
        """
        return {"filled_qty": 0.0, "fill_price": want_price, "open_qty": want_qty,
                "state": "UNKNOWN", "detail": "이 창구는 체결 확인을 지원하지 않는다"}

    def positions(self) -> list[dict]:
        """실계좌 보유. [{symbol, qty, avg}] — 못 읽으면 예외를 던진다(빈 목록 아님)."""
        raise NotImplementedError

    def cash(self) -> float:
        """주문 가능 현금."""
        raise NotImplementedError

    @staticmethod
    def unavailable() -> str:
        """쓸 수 없으면 그 이유. 쓸 수 있으면 빈 문자열."""
        return ""


class TossVenue(Venue):
    """토스증권 OpenAPI — 해외/국내 주문. 토스에는 모의투자 서버가 없다.

    그래서 실주문은 AI_TRADER_LIVE=1 일 때만 나간다. 시세 조회 토큰은 이 클래스가 쥔다
    (TossFeed 도 이 토큰을 쓴다 — 계좌 헤더 없이 시세만 부르는 경로다).
    토스 토큰은 클라이언트당 1개만 유효하므로 프로세스 간 파일 캐시(lab/toss_token.json)로
    공유하고, 401(token-revoked) 시 최신 캐시 재사용 또는 1회 재발급으로 복구한다.
    """
    market = "US"
    currency = "USD"
    name = "토스증권"
    CAN_CONFIRM = True
    CONFIRM_TRIES, CONFIRM_WAIT = 3, 0.7
    _tok_lock = threading.Lock()
    _shared_token = ""
    _shared_exp = 0.0
    _shared_seq = ""

    def __init__(self):
        self._token = ""
        self._token_exp = 0.0
        self._seq = C.TOSS_ACCOUNT
        self.session = requests.Session()

    @staticmethod
    def unavailable() -> str:
        return "" if C.have_broker_keys() else "TOSS_CLIENT_ID / TOSS_CLIENT_SECRET 없음"

    @staticmethod
    def _key_hash() -> str:
        return hashlib.sha256(C.TOSS_CLIENT_ID.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _read_disk_token() -> tuple[str, float, str]:
        try:
            raw = json.loads(TOSS_TOKEN_CACHE.read_text(encoding="utf-8"))
        except Exception:
            return "", 0.0, ""
        if raw.get("key") != TossVenue._key_hash():
            return "", 0.0, ""
        return str(raw.get("token") or ""), float(raw.get("exp") or 0.0), str(raw.get("seq") or "")

    @staticmethod
    def _write_disk_token(token: str, exp: float, seq: str = "") -> None:
        try:
            TOSS_TOKEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
            prev_tok, prev_exp, prev_seq = TossVenue._read_disk_token()
            payload = {
                "key": TossVenue._key_hash(),
                "token": token or prev_tok,
                "exp": exp or prev_exp,
                "seq": seq or prev_seq,
            }
            tmp = TOSS_TOKEN_CACHE.with_suffix(f".tmp.{os.getpid()}")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp, TOSS_TOKEN_CACHE)
        except Exception:
            pass

    def token(self, force_refresh: bool = False, failed_token: str = "") -> str:
        now = time.time()
        with TossVenue._tok_lock:
            TOSS_TOKEN_LOCK.parent.mkdir(parents=True, exist_ok=True)
            lock_fh = TOSS_TOKEN_LOCK.open("a+", encoding="utf-8") if fcntl else None
            try:
                if lock_fh and fcntl:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
                # 1) 디스크 캐시가 더 최신이면(다른 프로세스가 재발급) 우선 채택한다.
                disk_tok, disk_exp, disk_seq = self._read_disk_token()
                if disk_seq and not TossVenue._shared_seq:
                    TossVenue._shared_seq = disk_seq
                if disk_tok and now < disk_exp - 60 and disk_tok != failed_token:
                    if force_refresh or disk_exp >= TossVenue._shared_exp:
                        TossVenue._shared_token, TossVenue._shared_exp = disk_tok, disk_exp
                        self._token, self._token_exp = disk_tok, disk_exp
                        return self._token
                # 2) 메모리 캐시가 유효하고 방금 실패한 토큰이 아니면 그대로 쓴다.
                if (not force_refresh and TossVenue._shared_token
                        and now < TossVenue._shared_exp - 60
                        and TossVenue._shared_token != failed_token):
                    self._token, self._token_exp = TossVenue._shared_token, TossVenue._shared_exp
                    return self._token
                # 3) 새로 발급하고 프로세스 간 공유 캐시에 원자적으로 기록한다.
                r = self.session.post(
                    f"{C.TOSS_BASE}/oauth2/token",
                    data={"grant_type": "client_credentials",
                          "client_id": C.TOSS_CLIENT_ID,
                          "client_secret": C.TOSS_CLIENT_SECRET},
                    timeout=10)
                r.raise_for_status()
                body = r.json()
                self._token = body["access_token"]
                self._token_exp = time.time() + int(body.get("expires_in", 3600))
                TossVenue._shared_token, TossVenue._shared_exp = self._token, self._token_exp
                self._write_disk_token(self._token, self._token_exp, TossVenue._shared_seq)
                return self._token
            finally:
                if lock_fh:
                    if fcntl:
                        try:
                            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                        except Exception:
                            pass
                    lock_fh.close()

    def _request(self, method: str, path: str, *, account: bool = False,
                 json_body: dict | None = None, params: dict | None = None) -> requests.Response:
        """401(token-revoked)과 429(rate-limit)를 자동 복구하는 토스 공통 요청."""
        last_resp = None
        for attempt in range(3):
            tok = self.token()
            headers = {"Authorization": f"Bearer {tok}"}
            if account:
                headers["X-Tossinvest-Account"] = self.account_seq()
            if json_body is not None:
                headers["Content-Type"] = "application/json"
            r = self.session.request(
                method, f"{C.TOSS_BASE}{path}",
                headers=headers, params=params, json=json_body, timeout=10)
            last_resp = r
            if r.status_code == 401 and attempt < 2:
                self.token(force_refresh=True, failed_token=tok)
                continue
            if r.status_code == 429 and method.upper() == "GET" and attempt < 2:
                try:
                    wait = float(r.headers.get("Retry-After") or 1)
                except ValueError:
                    wait = 1.0
                time.sleep(max(0.2, min(wait, 5.0)))
                continue
            return r
        return last_resp

    def accounts(self) -> list[dict]:
        """계좌 목록. 계좌·주문 API 가 요구하는 accountSeq 가 여기서 나온다."""
        r = self._request("GET", "/api/v1/accounts", account=False)
        r.raise_for_status()
        return _first_list(r.json(), "accounts", "result", "items")

    def account_seq(self) -> str:
        """TOSS_ACCOUNT 가 비어 있으면 계좌 목록에서 찾아낸다.

        사람이 accountSeq 를 미리 알 방법이 마땅치 않다 — 키만 넣으면 되게 하려면
        여기서 직접 물어보는 편이 낫다. .env 에 적어두면 그 값이 우선이다.
        """
        if self._seq:
            return self._seq
        if TossVenue._shared_seq:
            self._seq = TossVenue._shared_seq
            return self._seq
        _, _, disk_seq = self._read_disk_token()
        if disk_seq:
            self._seq = TossVenue._shared_seq = disk_seq
            return self._seq
        rows = self.accounts()
        if not rows:
            raise Rejected("토스 계좌 목록이 비어 있다 — WTS 에서 Open API 사용 계좌를 확인하라")
        seq = rows[0].get("accountSeq") or rows[0].get("account_seq") or rows[0].get("seq")
        if seq is None:
            raise Rejected(f"계좌 응답에서 accountSeq 를 못 찾았다: {sorted(rows[0])}")
        self._seq = str(seq)
        TossVenue._shared_seq = self._seq
        self._write_disk_token(TossVenue._shared_token, TossVenue._shared_exp, self._seq)
        return self._seq

    def _headers(self, account: bool = False) -> dict:
        h = {"Authorization": f"Bearer {self.token()}"}
        if account:
            h["X-Tossinvest-Account"] = self.account_seq()
        return h

    def holdings(self) -> dict:
        r = self._request("GET", "/api/v1/holdings", account=True)
        r.raise_for_status()
        return r.json()

    def positions(self) -> list[dict]:
        body = self.holdings()
        rows = _first_list(body, "items", "holdings", "result", "positions")
        out = []
        for row in rows:
            sym = str(row.get("symbol") or row.get("stockCode") or "").strip()
            qty = _num(row.get("quantity", row.get("qty")))
            if not sym or qty <= 0:
                continue
            try:
                if C.market_of(sym) != self.market:
                    continue
            except ValueError:
                continue
            last_px = row.get("currentPrice", row.get("lastPrice", row.get("marketPrice")))
            raw_avg = next(
                (row.get(k) for k in ("averagePurchasePrice", "avgPrice", "purchasePrice")
                 if row.get(k) is not None and str(row.get(k)).strip() != ""),
                None,
            )
            avg_val = _num(raw_avg) if raw_avg is not None else None
            item = {"symbol": sym, "qty": round_qty(sym, qty),
                    "avg": avg_val if (avg_val is not None and avg_val > 0) else None}
            if last_px is not None and _num(last_px) > 0:
                item["last"] = _num(last_px)
            out.append(item)
        return out

    def cash(self) -> float:
        r = self._request("GET", "/api/v1/buying-power", account=True,
                          params={"currency": self.currency})
        r.raise_for_status()
        body = r.json()
        node = body.get("result", body)
        return _num(node.get("cashBuyingPower", node.get("cash", node.get("amount"))))

    @staticmethod
    def order_body(symbol: str, side: str, qty: float, price: float) -> dict:
        """토스가 받는 주문 본문. 국내(KR)와 해외(US) 규칙을 각각 맞춘다.

        - 국내 (6자리)   → 지정가(LIMIT) + 정수 수량 + KRX 호가단위 내림 정수 가격
        - 해외 정수 수량 → 지정가(LIMIT) + quantity. 가격을 통제할 수 있으니 이쪽이 낫다.
        - 해외 소수점 매도 → 시장가(MARKET) + quantity (6자리까지)
        - 해외 소수점 매수 → 시장가(MARKET) + orderAmount (달러 금액). quantity 로 보내면
                          400 invalid-request 다. 정규장 밖이면 422 가 온다.
        """
        body = {"symbol": symbol, "side": side, "clientOrderId": uuid.uuid4().hex[:32]}
        if C.market_of(symbol) == "KR":
            from .kiwoom import snap_price
            iqty = int(round_qty(symbol, qty))
            if iqty <= 0:
                raise Rejected("국내 주문 수량은 1주 이상 정수여야 한다")
            return {**body, "orderType": "LIMIT", "price": str(snap_price(price)),
                    "quantity": str(iqty)}
        if float(qty).is_integer():
            return {**body, "orderType": "LIMIT", "price": _us_limit_price(price),
                    "quantity": str(int(qty))}
        if side == "SELL":
            return {**body, "orderType": "MARKET", "quantity": f"{qty:.6f}"}
        # ponytail: 체결 수량은 시장가라 요청과 다르다. 다음 sync() 가 장부를 맞춘다.
        return {**body, "orderType": "MARKET", "orderAmount": _usd_amount(qty, price)}

    def send(self, symbol: str, side: str, qty: float, price: float) -> dict:
        if not C.LIVE_TRADING:
            return {"skipped": "AI_TRADER_LIVE != 1", "venue": self.name,
                    "symbol": symbol, "side": side, "qty": qty}
        # clientOrderId 를 한 번만 만들어 401 재시도 시에도 멱등성을 보장한다.
        payload = self.order_body(symbol, side, qty, price)
        r = self._request("POST", "/api/v1/orders", account=True, json_body=payload)
        if r.status_code >= 400:
            raise Rejected(f"toss {r.status_code}: {r.text[:200]}")
        body = r.json()
        node = body.get("result", body) if isinstance(body, dict) else {}
        ord_no = node.get("orderId") or node.get("order_id") or body.get("orderId")
        if isinstance(body, dict):
            body.setdefault("venue", self.name)
            if ord_no:
                body.setdefault("ord_no", str(ord_no))
        return body

    def buy_amount(self, symbol: str, amount_usd: float) -> dict:
        """해외주식을 달러 금액으로 시장가 매수한다. 소액 실계좌 검증에도 같은 경로를 쓴다."""
        amount = Decimal(str(amount_usd)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if amount <= 0:
            raise Rejected("order amount must be positive")
        if not C.LIVE_TRADING:
            return {"skipped": "AI_TRADER_LIVE != 1", "venue": self.name,
                    "symbol": symbol, "side": "BUY", "orderAmount": format(amount, "f")}
        body = {"symbol": symbol, "side": "BUY", "orderType": "MARKET",
                "orderAmount": format(amount, "f"), "clientOrderId": uuid.uuid4().hex[:32]}
        r = self._request("POST", "/api/v1/orders", account=True, json_body=body)
        if r.status_code >= 400:
            raise Rejected(f"toss {r.status_code}: {r.text[:200]}")
        return r.json()

    def order_detail(self, order_id: str) -> dict:
        """주문 상태와 실제 체결 수량을 조회한다."""
        r = self._request("GET", f"/api/v1/orders/{order_id}", account=True)
        if r.status_code >= 400:
            raise Rejected(f"toss {r.status_code}: {r.text[:200]}")
        return r.json()

    def confirm(self, sent: dict, symbol: str, want_qty: float,
                want_price: float) -> dict:
        """토스 원장에서 실제 체결 수량·가격을 확인한다. 미체결 지정가를 보유로 착각하지 않는다."""
        node = sent.get("result", sent) if isinstance(sent, dict) else {}
        order_id = str(sent.get("ord_no") or node.get("orderId") or node.get("order_id") or "").strip()
        if not order_id:
            return {"filled_qty": 0.0, "fill_price": want_price, "open_qty": want_qty,
                    "state": "UNKNOWN", "detail": "토스 응답에 orderId 가 없다"}
        last_err = None
        for i in range(self.CONFIRM_TRIES):
            try:
                raw = self.order_detail(order_id)
                d = raw.get("result", raw) if isinstance(raw, dict) else {}
                filled = _num(d.get("filledQuantity", d.get("executedQuantity", d.get("filledQty", 0))))
                rem = d.get("remainingQuantity", d.get("unfilledQuantity", d.get("openQty")))
                open_qty = _num(rem) if rem is not None else max(0.0, want_qty - filled)
                px = _num(d.get("averageExecutionPrice", d.get("filledPrice", d.get("executionPrice"))))
                status = str(d.get("status") or d.get("orderStatus") or "").upper()
                if filled > 0 and open_qty <= QTY_EPSILON:
                    state = "FILLED"
                elif filled > 0:
                    state = "PARTIALLY_FILLED"
                elif status in ("CANCELED", "CANCELLED", "REJECTED", "EXPIRED"):
                    state = status
                else:
                    state = "ACCEPTED"
                if state in ("FILLED", "CANCELED", "CANCELLED", "REJECTED", "EXPIRED") or i == self.CONFIRM_TRIES - 1:
                    return {
                        "filled_qty": round_qty(symbol, filled),
                        "fill_price": float(px or want_price),
                        "open_qty": round_qty(symbol, open_qty),
                        "state": state,
                        "detail": status or "toss order_detail",
                    }
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:80]}"
            if i < self.CONFIRM_TRIES - 1:
                time.sleep(self.CONFIRM_WAIT)
        return {"filled_qty": 0.0, "fill_price": want_price, "open_qty": want_qty,
                "state": "UNKNOWN", "detail": last_err or "토스 체결 조회 실패"}


class KiwoomVenue(Venue):
    """키움 REST — 국내주식 주문. 토스와 달리 모의투자 서버(mockapi)가 따로 있다.

    demo 주문은 돈이 걸리지 않으므로 AI_TRADER_LIVE 없이도 나간다.
    real 은 토스와 같은 규칙이다: AI_TRADER_LIVE=1 이어야만 나간다.
    """
    market = "KR"
    name = "키움증권"
    CAN_CONFIRM = True

    def __init__(self):
        from .kiwoom import Kiwoom
        self.api = Kiwoom()
        self.name = f"키움증권({self.api.mode})"

    @staticmethod
    def unavailable() -> str:
        if C.have_kiwoom_keys():
            return ""
        return (f"KIWOOM_MODE={C.KIWOOM_MODE} 에 맞는 "
                f"APP_KEY{C._KW_SUFFIX}/APP_SECRET{C._KW_SUFFIX} 없음")

    def positions(self) -> list[dict]:
        return self._positions_from(self.api.balance())

    @staticmethod
    def _positions_from(bal: dict) -> list[dict]:
        """잔고 응답 → 보유 종목. 파싱은 kiwoom.balance_rows 한 곳에서만 한다.

        symbol/qty/avg 는 RoutedBroker.sync 가 장부를 맞출 때 쓰고, 나머지(현재가·평가금액·
        평가손익)는 화면이 쓴다. 증권사가 안 준 값은 None 으로 남는다 — 매입가에서
        되계산해 채우면 손익이 영원히 0 으로 보인다.
        """
        from .kiwoom import balance_rows
        return [{**row, "qty": round_qty(row["symbol"], row["qty"])}
                for row in balance_rows(bal)]

    def orders(self) -> list[dict]:
        """오늘 주문 현황(미체결+체결). 주문이 원장에 닿았는지 화면에서 확인하는 용도."""
        return self.api.orders()

    def summary(self) -> dict:
        """대시보드용 모의계좌 요약. 같은 잔고 TR을 중복 호출하지 않는다."""
        from .kiwoom import balance_total
        bal = self.api.balance()
        dep = self.api.deposit()
        cash = _avail(dep)
        tot = balance_total(bal)
        # 추정예탁자산이 비면 예수금+평가금액으로 대신한다. 둘 다 없으면 지어내지 않는다.
        assets = tot["assets"] or ((cash + tot["eval_amount"])
                                   if tot["eval_amount"] is not None else None)
        return {"cash": cash, "equity": assets,
                "pnl": tot["pnl"], "return_pct": tot["return_pct"],
                "invested": tot["invested"], "eval_amount": tot["eval_amount"],
                "positions": self._positions_from(bal)}

    def cash(self) -> float:
        dep = self.api.deposit()
        node = dep if isinstance(dep, dict) else {}
        return _avail(node)

    # 접수 직후 원장에 체결이 찍히기까지는 시차가 있다. 지정가는 몇 초로 안 끝나므로
    # 여기서 오래 기다리지 않는다 — 안 찍혔으면 미체결로 남기고 다음 사이클이 대조한다.
    CONFIRM_TRIES, CONFIRM_WAIT = 3, 0.7

    def confirm(self, sent: dict, symbol: str, want_qty: float,
                want_price: float) -> dict:
        """주문번호로 실제 체결 수량·가격을 읽는다. 모르면 UNKNOWN 이라고 말한다.

        이것이 없으면 접수 응답만 보고 장부를 움직인다 — 지정가가 호가에 닿지도
        않았는데 보유가 늘고 현금이 빠지고 저널에 FILLED 가 찍혔다. 그 뒤의 모든
        숫자(주문가능금액·손절선·20% 상한·당일 손익)가 거짓 위에서 계산된다.
        """
        ord_no = str(sent.get("ord_no") or "").strip()
        if not ord_no:
            return {"filled_qty": 0.0, "fill_price": want_price, "open_qty": want_qty,
                    "state": "UNKNOWN", "detail": "주문번호가 안 왔다"}
        last = None
        for i in range(self.CONFIRM_TRIES):
            try:
                rows = [r for r in self.api.orders(symbol) if r["order_no"] == ord_no]
            except Exception as exc:
                last = f"{type(exc).__name__}: {str(exc)[:80]}"
                rows = []
            if rows:
                r = rows[0]
                filled = float(r.get("filled_qty") or 0)
                open_qty = float(r.get("open_qty") or 0)
                # 체결가가 비면 체결수량도 못 믿는다 — 지어내지 않는다.
                px = r.get("filled_price") or (want_price if filled else None)
                if filled > 0 and not px:
                    return {"filled_qty": 0.0, "fill_price": want_price,
                            "open_qty": filled + open_qty, "state": "UNKNOWN",
                            "detail": f"체결 {filled} 인데 체결가가 없다"}
                state = ("FILLED" if filled > 0 and open_qty == 0 else
                         "PARTIALLY_FILLED" if filled > 0 else "ACCEPTED")
                return {"filled_qty": filled, "fill_price": float(px or want_price),
                        "open_qty": open_qty, "state": state,
                        "detail": r.get("state") or ""}
            if i < self.CONFIRM_TRIES - 1:
                time.sleep(self.CONFIRM_WAIT)
        # 주문번호는 받았는데 목록에 없다. 접수는 됐으니 미체결로 본다 — 재주문 금지.
        return {"filled_qty": 0.0, "fill_price": want_price, "open_qty": want_qty,
                "state": "ACCEPTED" if last is None else "UNKNOWN",
                "detail": last or "원장 주문목록에 아직 안 보인다"}

    def send(self, symbol: str, side: str, qty: int, price: float) -> dict:
        if self.api.mode == "real" and not C.LIVE_TRADING:
            return {"skipped": "AI_TRADER_LIVE != 1", "venue": self.name,
                    "symbol": symbol, "side": side, "qty": qty}
        from .kiwoom import snap_price
        try:
            return self.api.order(symbol, side, qty, snap_price(price))
        except Exception as exc:  # 원장 거절로 랩을 세우지 않는다 — 기록하고 다음 판단으로
            raise Rejected(f"kiwoom: {exc}") from None


class TossKrVenue(TossVenue):
    """토스증권 OpenAPI — 국내주식 주문(KRW). 키움 키 없이 토스만으로 국장을 할 때 쓴다."""
    market = "KR"
    currency = "KRW"
    name = "토스증권(국내)"


def kr_venue_class() -> type[Venue]:
    """국내 주문 창구 선택: AI_TRADER_KR_VENUE=toss|kiwoom|auto (auto 는 키움 우선, 없으면 토스)."""
    if C.KR_VENUE == "toss":
        return TossKrVenue
    if C.KR_VENUE == "kiwoom":
        return KiwoomVenue
    if C.have_kiwoom_keys():
        return KiwoomVenue
    return TossKrVenue if C.have_broker_keys() else KiwoomVenue


VENUES = {"KR": kr_venue_class(), "US": TossVenue}


def _settle(broker, venue, sent, symbol, sleeve, side, want_qty, want_price) -> dict:
    """창구에 실제 체결을 물어 **그만큼만** 장부에 넣는다.

    전에는 접수 응답을 받자마자 요청 수량 전부를 관측가로 장부에 넣었다. 지정가가
    호가에 닿지도 않았는데 보유가 늘고 현금이 빠지고 저널에 FILLED 가 찍혔다 —
    그 뒤의 주문가능금액·손절선·20% 상한·당일 손익이 전부 거짓 위에서 계산됐다.

    확인을 지원하지 않는 창구(토스)는 예전처럼 요청대로 넣되 state='ASSUMED' 로
    남긴다. 동작을 바꾸지 않으면서, 확인하지 않은 것을 확인했다고 적지는 않는다.
    """
    if venue is None:
        # 로컬 모의원장은 우리가 체결시키므로 즉시체결이 사실이다.
        actual = {"filled_qty": want_qty, "fill_price": want_price, "open_qty": 0.0,
                  "state": "FILLED", "detail": "로컬 모의원장"}
    elif venue.CAN_CONFIRM:
        actual = venue.confirm(sent, symbol, want_qty, want_price)
    else:
        actual = {"filled_qty": want_qty, "fill_price": want_price, "open_qty": 0.0,
                  "state": "ASSUMED",
                  "detail": f"{venue.name} 은 체결 확인을 지원하지 않는다 — 요청대로 가정했다"}

    filled = float(actual.get("filled_qty") or 0)
    if filled <= 0:
        # 미체결은 보유가 아니다. 장부를 건드리지 않고 무엇이 됐는지만 돌려준다.
        return {"qty": 0.0, "price": actual.get("fill_price"), "cost": 0.0,
                "proceeds": 0.0, "realized_pnl": None,
                "broker": sent, "confirm": actual}

    px = float(actual.get("fill_price") or want_price)
    fill = (PaperBroker.buy(broker, symbol, sleeve, filled, px) if side == "BUY"
            else PaperBroker.sell(broker, symbol, filled, px))
    fill["broker"] = sent
    fill["confirm"] = actual
    return fill


class RoutedBroker(PaperBroker):
    """실계좌 집행. 회계·가드레일은 PaperBroker 그대로, 주문만 시장별 창구로 내려보낸다.

    한 포트폴리오가 국내와 해외를 같이 담으므로 창구는 종목마다 갈린다.
    키가 없는 시장은 조용히 넘어가지 않고 주문을 거절한다 — 안 나간 주문을
    체결된 것처럼 장부에 적으면 그 뒤 모든 숫자가 거짓말이 된다.
    """
    mode = "routed"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.venues: dict[str, Venue] = {}
        self.blocked: dict[str, str] = {}
        for market, cls in VENUES.items():
            why = cls.unavailable()
            if why:
                self.blocked[market] = why
                continue
            try:
                self.venues[market] = cls()
            except Exception as exc:
                self.blocked[market] = f"{type(exc).__name__}: {exc}"
        if not self.venues:
            raise RuntimeError("쓸 수 있는 증권사가 없다 — " +
                               " / ".join(f"{m}: {w}" for m, w in self.blocked.items()))
        self.mode = "routed:" + "+".join(
            f"{m}={v.name}" for m, v in sorted(self.venues.items()))

    def sync(self, prices: dict[str, float] | None = None) -> dict:
        """실계좌 잔고를 내부 장부로 끌어온다. 라이브 시작 전에 반드시 한 번 맞춘다.

        내부 장부가 실계좌와 어긋나면 슬리브 회계·20% 상한·손절 -7% 가 전부 허구 위에서
        계산된다. 그래서 한 창구라도 못 읽으면 예외를 던진다 — 모른 채로 실매매하지 않는다.

        슬리브는 실계좌에 없는 개념이라 기존 장부의 배정을 유지하고, 처음 보는 종목은
        변동성을 모르므로 AGGRESSIVE 로 둔다(더 보수적인 상한이 걸리는 쪽).
        """
        known = {s: p.sleeve for s, p in self.positions.items()}
        trimmed = {s for s, p in self.positions.items() if p.trimmed}   # 실계좌는 익절 이력을 모른다
        positions, cash_by_market, failed, mark_prices = {}, {}, {}, dict(prices or {})
        for market, venue in self.venues.items():
            # 유니버스에 없는 시장(예: US 전용 3만원 실행 시 KR)은 동기화에서 제외해 통합증거금 현금 중복 합산을 막는다.
            has_pos = any(C.market_of(s) == market for s in self.positions)
            if C.MARKET_WEIGHTS.get(market, 0) <= 0 and not has_pos:
                continue
            try:
                rows = venue.positions()
                cash_by_market[market] = venue.cash()
            except Exception as exc:
                failed[market] = f"{type(exc).__name__}: {str(exc)[:160]}"
                continue
            for row in rows:
                sym = row["symbol"]
                if row.get("avg") is None or float(row["avg"]) <= 0:
                    # 매입가를 모르면 손절 -7% 도 20% 상한도 계산할 수 없다.
                    # 0 으로 채우고 넘어가면 그 종목은 영원히 수익률 0% 로 보인다.
                    failed[market] = f"{sym} 의 매입가를 증권사가 주지 않았다"
                    break
                sleeve = known.get(sym, "AGGRESSIVE")
                positions[sym] = Position(sym, sleeve, round_qty(sym, row["qty"]), float(row["avg"]),
                                          trimmed=sym in trimmed)
                if sym not in mark_prices and row.get("last"):
                    mark_prices[sym] = float(row["last"])
        if failed:
            raise RuntimeError("실계좌 잔고를 못 읽었다 — 장부를 맞추지 못한 채로는 실매매하지 않는다: "
                               + " / ".join(f"{m}: {w}" for m, w in failed.items()))

        self.positions = positions
        self.cash_by_market = dict(cash_by_market)
        total_cash = sum(c * (C.USD_KRW if m == "US" else 1)
                         for m, c in cash_by_market.items())
        # 소액 실전(예: AI_TRADER_MAX_BUDGET_KRW=30000)이면 실제 잔고가 더 많아도 예산 상한만 장부에 배정한다.
        if C.MAX_BUDGET_KRW > 0 and total_cash > C.MAX_BUDGET_KRW:
            ratio = C.MAX_BUDGET_KRW / total_cash
            self.cash_by_market = {m: c * ratio for m, c in self.cash_by_market.items()}
            total_cash = C.MAX_BUDGET_KRW
        # 슬리브별 현금은 증권사가 모른다. 사람이 정한 6:4 비율로 나눈다.
        self.cash = {k: total_cash * w for k, w in C.SLEEVES.items()}
        # 기준자산은 가능하면 시가(mark_prices), 없으면 매입가 기준으로 잡는다.
        eval_px = {s: mark_prices.get(s, p.avg) for s, p in positions.items()}
        self.adopt_account_baseline(self.equity(eval_px))
        return {"positions": len(positions), "cash": round(total_cash),
                "by_market": {m: round(c, 2) for m, c in cash_by_market.items()},
                "usd_krw": C.USD_KRW}

    def venue_for(self, symbol: str) -> Venue:
        market = C.market_of(symbol)
        venue = self.venues.get(market)
        if venue is None:
            raise Rejected(f"{symbol} 은 {market} 인데 창구가 없다: "
                           f"{self.blocked.get(market, '미지원 시장')}")
        return venue

    def _send(self, symbol: str, side: str, qty: float, price: float) -> dict:
        return self.venue_for(symbol).send(symbol, side, qty, price)

    def _probe(self) -> PaperBroker:
        return PaperBroker(
            cash=dict(self.cash),
            positions={s: Position(p.symbol, p.sleeve, p.qty, p.avg, trimmed=p.trimmed)
                       for s, p in self.positions.items()},
            realized=dict(self.realized), day=self.day, day_num=self.day_num,
            day_start_equity=self.day_start_equity, baseline_day=self.baseline_day,
            halted=self.halted, sl_cooldown=dict(self.sl_cooldown))

    def buy(self, symbol: str, sleeve: str, qty: float, price: float) -> dict:
        self.venue_for(symbol)               # 창구가 없으면 장부를 건드리기 전에 막는다
        market = C.market_of(symbol)
        cbm = getattr(self, "cash_by_market", None)
        if cbm is not None and market in cbm:
            need_native = round_qty(symbol, qty) * float(price) * (1 + FEE_RATE)
            if need_native > float(cbm[market]):
                raise Rejected(
                    f"insufficient {market} buying power: need {need_native:.2f}, have {cbm[market]:.2f}")
        probe_fill = self._probe().buy(symbol, sleeve, qty, price)
        sent = self._send(symbol, "BUY", probe_fill["qty"], price)
        if sent.get("skipped"):
            raise Rejected(str(sent["skipped"]))
        fill = _settle(self, self.venue_for(symbol), sent, symbol, sleeve, "BUY",
                       probe_fill["qty"], price)
        if cbm is not None and market in cbm and float(fill.get("qty") or 0) > 0:
            used_native = float(fill["qty"]) * float(fill.get("price") or price) * (1 + FEE_RATE)
            cbm[market] = max(0.0, float(cbm[market]) - used_native)
        return fill

    def sell(self, symbol: str, qty: float, price: float) -> dict:
        self.venue_for(symbol)
        probe_fill = self._probe().sell(symbol, qty, price)
        sent = self._send(symbol, "SELL", probe_fill["qty"], price)
        if sent.get("skipped"):
            raise Rejected(str(sent["skipped"]))
        return _settle(self, self.venue_for(symbol), sent, symbol, None, "SELL",
                       probe_fill["qty"], price)


class HybridMockBroker(PaperBroker):
    """국내는 키움 모의주문, 해외는 로컬 모의체결을 쓰는 브로커."""
    mode = "mock:KR=키움+US=paper"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.kr = KiwoomVenue() if C.have_kiwoom_keys() and C.KIWOOM_MODE == "demo" else None

    @classmethod
    def load(cls, path=None):
        return super().load(path or C.MOCK_STATE)

    def save(self, path=None) -> None:
        return super().save(path or C.MOCK_STATE)

    def _probe(self) -> PaperBroker:
        return PaperBroker(
            cash=dict(self.cash),
            positions={s: Position(p.symbol, p.sleeve, p.qty, p.avg, trimmed=p.trimmed)
                       for s, p in self.positions.items()},
            realized=dict(self.realized), day=self.day, day_num=self.day_num,
            day_start_equity=self.day_start_equity, baseline_day=self.baseline_day,
            halted=self.halted, sl_cooldown=dict(self.sl_cooldown))

    def buy(self, symbol: str, sleeve: str, qty: float, price: float) -> dict:
        probe_fill = self._probe().buy(symbol, sleeve, qty, price)
        sent = None
        if C.market_of(symbol) == "KR":
            if self.kr is None:
                raise Rejected("키움 모의투자 창구가 없다")
            sent = self.kr.send(symbol, "BUY", probe_fill["qty"], price)
            return _settle(self, self.kr, sent, symbol, sleeve, "BUY", probe_fill["qty"], price)
        return _settle(self, None, {"venue": "해외 로컬 모의원장", "paper": True},
                       symbol, sleeve, "BUY", probe_fill["qty"], price)

    def sell(self, symbol: str, qty: float, price: float) -> dict:
        probe_fill = self._probe().sell(symbol, qty, price)
        sent = None
        if C.market_of(symbol) == "KR":
            if self.kr is None:
                raise Rejected("키움 모의투자 창구가 없다")
            sent = self.kr.send(symbol, "SELL", probe_fill["qty"], price)
            return _settle(self, self.kr, sent, symbol, None, "SELL",
                           probe_fill["qty"], price)
        return _settle(self, None, {"venue": "해외 로컬 모의원장", "paper": True},
                       symbol, None, "SELL", probe_fill["qty"], price)


def make_broker(paper: bool = True, mock: bool = False):
    """paper=True 면 자체 장부, False 면 시장별로 실제 증권사에 낸다."""
    if mock:
        return HybridMockBroker.load()
    if paper:
        return PaperBroker.load()
    return RoutedBroker.load()
