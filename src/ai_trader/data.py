"""시장 관측. 여기에는 매매 신호가 없다 — 사실만 모아서 brain 에 넘긴다.

TossFeed      — 토스증권 OpenAPI 캔들/현재가 (키 있을 때)
SyntheticFeed — 시드 고정 랜덤워크. 키 없이도 랩 전체가 돌아가게 하는 대역
news()        — 구글 뉴스 RSS (키 불필요). 실시간 헤드라인.
"""
from __future__ import annotations

import json
import math
import os
import random
import time
from concurrent import futures
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import requests

from . import config as C, indicators, news as news_feed, quant, sectors

KST = timezone(timedelta(hours=9))
ET = ZoneInfo("America/New_York")
# KRX 세션 (KST 기준 분). 2026-09-14 애프터마켓이 신설되면서 같은 날
# 기존 시간외단일가(16:00~18:00, 10분 단일가)는 폐지됐다.
# 평소의 장 판정은 토스 장 운영 달력(calendar_sessions)이 한다. 이 표는 달력을
# 못 읽었을 때 물러나는 자리와 화면의 세션 이름에만 쓴다.
KRX_SESSIONS = {
    "pre_close": (8 * 60 + 30, 8 * 60 + 40),    # 장전 시간외종가 — 전일 종가
    "regular": (9 * 60, 15 * 60 + 30),          # 정규장
    "post_close": (15 * 60 + 40, 16 * 60),      # 장후 시간외종가 — 당일 종가
    "after": (16 * 60, 20 * 60),                # 애프터마켓 — 2026-09-14 신설
}
# 달력을 못 읽었을 때 국장을 연 것으로 볼 세션. 모를 때는 좁게 — 기본은 정규장만.
KR_SESSIONS = tuple(s.strip() for s in
                    os.getenv("AI_TRADER_KR_SESSIONS", "regular").split(",") if s.strip())
_unknown = set(KR_SESSIONS) - set(KRX_SESSIONS)
if _unknown:  # .env 오타로 매매가 조용히 멈추거나 엉뚱한 때 도는 것을 막는다
    raise ValueError(f"AI_TRADER_KR_SESSIONS 에 모르는 세션 {sorted(_unknown)} "
                     f"— 가능한 값: {sorted(KRX_SESSIONS)}")
SESSION_ET = (9 * 60 + 30, 16 * 60)
# 관측 팩을 만들 때 종목별로 병렬 조회한다. 토스 시세 한도(초당 15~20)를 넘지 않는 선.
FETCH_WORKERS = int(os.getenv("AI_TRADER_FETCH_WORKERS", "8"))

NAMES = {
    "005930": "삼성전자", "000660": "SK하이닉스", "373220": "LG에너지솔루션",
    "207940": "삼성바이오로직스", "005380": "현대차", "035420": "NAVER",
    "035720": "카카오", "068270": "셀트리온", "105560": "KB금융",
    "051910": "LG화학", "247540": "에코프로비엠", "086520": "에코프로",
    "196170": "알테오젠", "058470": "리노공업", "277810": "레인보우로보틱스",
    "042700": "한미반도체", "022100": "포스코DX", "095340": "ISC",
    "900140": "엘브이엠씨홀딩스", "053610": "프로텍",
    "AAPL": "Apple", "MSFT": "Microsoft", "NVDA": "NVIDIA", "AMZN": "Amazon",
    "GOOGL": "Alphabet", "META": "Meta", "TSLA": "Tesla",
    "SPY": "SPDR S&P 500", "QQQ": "Invesco QQQ", "SPYM": "SPDR Portfolio S&P 500",
}


def session_now(now: datetime | None = None) -> bool:
    """지금이 주문을 낼 KRX 세션인가. 휴장일 여부는 모른다 — 개장일 판정과 AND 로 쓴다."""
    now = now or datetime.now(KST)
    minute = now.hour * 60 + now.minute
    return any(KRX_SESSIONS[name][0] <= minute < KRX_SESSIONS[name][1]
               for name in KR_SESSIONS)


def session_label(now: datetime | None = None) -> str:
    """지금 열려 있는 세션 이름. 어디에도 안 걸리면 빈 문자열 — 화면과 로그가 쓴다."""
    now = now or datetime.now(KST)
    minute = now.hour * 60 + now.minute
    for name, (start, end) in KRX_SESSIONS.items():
        if start <= minute < end:
            return name
    return ""


def us_session_now(now: datetime | None = None, order_amount: bool = False) -> bool:
    """미국 정규장 시간대인가. 금액·소수점 주문은 마감 1시간 전까지만 허용된다."""
    now = now.astimezone(ET) if now is not None else datetime.now(ET)
    end = 15 * 60 if order_amount else SESSION_ET[1]
    return SESSION_ET[0] <= now.hour * 60 + now.minute < end


TOSS_SESSIONS = ("dayMarket", "preMarket", "regularMarket", "afterMarket")
# 매매하는 세션. 국장·미장 모두 정규장만 한다 (사용자 결정, 2026-12-08). 프리·애프터·
# 데이마켓은 토스가 주문을 받아도 거래가 얇고, 국장 조건주문(서버 손절)은 KRX 정규장에서만 발동한다.
TRADE_SESSIONS = ("regularMarket",)


def calendar_sessions(body) -> list[tuple[datetime, datetime]] | None:
    """토스 장 운영 응답에서 매매하는 세션(TRADE_SESSIONS) 구간을 뽑는다. 모르는 형태면 None.

    국장은 today.integrated.{pre,regular,after}Market (KRX+NXT 통합, 정규장 09:00~15:30),
    미장은 today.{day,pre,regular,after}Market. 휴장일은 null 이다.
    미장 정규장은 자정을 넘어 '전 영업일'에 속하므로 전일·당일·익일을 다 본다.
    시각이 응답에 있으므로 서머타임·휴장일·조기폐장을 코드가 외울 필요가 없다.
    """
    node = body.get("result", body) if isinstance(body, dict) else None
    if not isinstance(node, dict) or "today" not in node:
        return None
    spans, known = [], False
    for key in ("previousBusinessDay", "today", "nextBusinessDay"):
        day = node.get(key)
        if not isinstance(day, dict):
            continue
        if "integrated" in day:
            known, day = True, day["integrated"]
            if not isinstance(day, dict):
                continue                      # 국장 휴장
        for name in TOSS_SESSIONS:
            if name not in day:
                continue
            known = True
            if name not in TRADE_SESSIONS:
                continue
            sess = day[name]
            if not isinstance(sess, dict):
                continue                      # 그 세션은 오늘 없다
            try:
                spans.append((datetime.fromisoformat(sess["startTime"]),
                              datetime.fromisoformat(sess["endTime"])))
            except (KeyError, TypeError, ValueError):
                return None                   # 시각을 못 읽으면 추측하지 않는다
    return spans if known else None


def describe(closes: list[float], volumes: list[float]) -> dict:
    """서술 통계. 판단이 아니라 관측 — 임계값도 없고 매수/매도 결론도 없다."""
    if len(closes) < 2:
        return {}
    rets = [(closes[i] - closes[i - 1]) / closes[i - 1] for i in range(1, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    def chg(n: int) -> float | None:
        if len(closes) <= n:
            return None
        return round((closes[-1] - closes[-1 - n]) / closes[-1 - n] * 100, 2)
    recent_vol = volumes[-5:] or [0]
    return {
        "last": round(closes[-1], 2),
        "chg_1d_pct": chg(1), "chg_5d_pct": chg(5), "chg_20d_pct": chg(20),
        "daily_vol_pct": round(math.sqrt(var) * 100, 2),
        "range_60d_pct": round((max(closes) - min(closes)) / min(closes) * 100, 2),
        "pos_in_60d_range": round(
            (closes[-1] - min(closes)) / (max(closes) - min(closes) + 1e-9), 3),
        "volume_last": int(volumes[-1]) if volumes else None,
        "volume_vs_20d": round(
            (sum(recent_vol) / len(recent_vol)) / (sum(volumes[-20:]) / max(len(volumes[-20:]), 1) + 1e-9), 2
        ) if len(volumes) >= 5 else None,
    }


INTRADAY_LOOKBACK = {"chg_30m_pct": 30, "chg_2h_pct": 120}   # 키 → 몇 분 전과 비교하나


def intraday(bars: list[dict]) -> dict:
    """오늘 정규장 1분봉으로 잰 장중 등락. 측정이지 판단이 아니다.

    기준은 시가가 아니라 'N분 전'이다. 시가에는 밤사이 갭이 섞여 장중 흐름을 가린다.
    오늘 정규장 봉이 그만큼 안 쌓였으면 None 이다 — 어제·프리마켓 봉으로 메우면 갭이 다시 섞인다.
    """
    if not bars:
        return {"unavailable": "오늘 정규장 1분봉 없음"}
    times = [datetime.fromisoformat(b["date"]) for b in bars]
    last = bars[-1]["close"]
    out: dict = {"bars_today": len(bars)}
    for key, minutes in INTRADAY_LOOKBACK.items():
        cutoff = times[-1] - timedelta(minutes=minutes)
        ref = next((b["close"] for t, b in zip(reversed(times), reversed(bars)) if t <= cutoff), None)
        out[key] = round((last - ref) / ref * 100, 2) if ref else None
    return out


def intraday_breadth(observations: list[dict]) -> dict:
    """관측 종목이 장중에 한쪽으로 쏠렸나 — 시장별 2시간 등락의 등가중 평균과 오른·내린 종목 수.

    종목 하나보다 묶음 전체의 방향과 세기를 먼저 보게 하려는 측정이다. 쏠린 날 무엇을 할지는 brain 이 정한다.
    """
    moves: dict[str, list[float]] = {}
    for obs in observations:
        v = (obs.get("intraday") or {}).get("chg_2h_pct")
        if v is not None:
            moves.setdefault(obs.get("market") or C.market_of(obs["symbol"]), []).append(v)
    return {m: {"symbols": len(vs), "avg_chg_2h_pct": round(sum(vs) / len(vs), 2),
                "up": sum(v > 0 for v in vs), "down": sum(v < 0 for v in vs)}
            for m, vs in moves.items()}


@dataclass
class SyntheticFeed:
    """키 없이 도는 결정론적 시장. 한 달 테스트와 self-check 를 여기서 돌린다."""
    seed: int = 20260913
    days: int = 120
    source = "synthetic"

    def __post_init__(self):
        self._series: dict[str, list[dict]] = {}
        start = datetime.now(KST).date() - timedelta(days=self.days - 1)
        for i, sym in enumerate(C.UNIVERSE):
            rnd = random.Random(self.seed + i)
            price = rnd.uniform(20_000, 180_000)
            drift = rnd.uniform(-0.0012, 0.0018)
            sigma = rnd.uniform(0.012, 0.045)  # 종목마다 변동성이 다르다 → 안정/공격 구분 여지
            bars = []
            for d in range(self.days):
                prev = price
                price = max(500.0, price * (1 + rnd.gauss(drift, sigma)))
                # 고가·저가가 없으면 ADX 와 매물대가 계산되지 않는다 — 봉을 온전히 만든다
                wick = abs(rnd.gauss(0, sigma / 3))
                bars.append({
                    "date": (start + timedelta(days=d)).isoformat(),
                    "open": round(prev, 1),
                    "high": round(max(prev, price) * (1 + wick), 1),
                    "low": round(min(prev, price) * (1 - wick), 1),
                    "close": round(price, 1),
                    "volume": float(int(rnd.uniform(1e5, 9e6))),
                })
            self._series[sym] = bars
        self.cursor = self.days - 1

    def candles(self, symbol: str, n: int = 60) -> list[dict]:
        bars = self._series.get(symbol, [])
        end = min(self.cursor + 1, len(bars))
        return bars[max(0, end - n):end]

    def price(self, symbol: str) -> float:
        c = self.candles(symbol, 1)
        return c[-1]["close"] if c else 0.0

    def prices(self, symbols: list[str]) -> dict[str, float]:
        return {s: self.price(s) for s in symbols}

    def advance(self) -> bool:
        if self.cursor + 1 >= self.days:
            return False
        self.cursor += 1
        return True

    def is_open(self, market: str | None = None) -> bool:
        return True  # 시뮬레이터에는 주말이 없다

    def is_open_for(self, symbol: str) -> bool:
        return True


@dataclass
class TossFeed:
    source = "toss"

    def __post_init__(self):
        from .broker import TossVenue
        self._auth = TossVenue()  # 시세는 계좌 헤더 없이 토큰만으로 부른다
        self.session = requests.Session()
        self._cal: dict[str, tuple[float, bool]] = {}

    def _get(self, path: str, **params):
        for _ in range(3):
            token = self._auth.token()
            r = self.session.get(f"{C.TOSS_BASE}{path}",
                                 headers={"Authorization": f"Bearer {token}"},
                                 params=params, timeout=10)
            if r.status_code == 429:  # 토스가 재시도 시점을 헤더로 알려준다
                time.sleep(min(float(r.headers.get("Retry-After", 1)), 5))
                continue
            if r.status_code == 401:  # 다른 곳에서 새 토큰을 받아 이 토큰이 죽었다
                self._auth.drop_token(token)
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def is_open(self, market: str | None = None) -> bool:
        """정규장이면 열림 — 국장 09:00~15:30, 미장 23:30~06:00(서머타임 22:30~05:00).

        세션 시각은 토스 장 운영 달력이 정한다. 프리·애프터·데이마켓은 닫힌 것으로 본다.
        달력을 못 읽으면 정규장 시각과 요일로 물러난다 — 이때는 공휴일을 못 거른다.
        """
        if market is None:
            markets = {C.market_of(s) for s in C.UNIVERSE}
            return any(self.is_open(m) for m in markets)
        if market not in C.MARKETS:
            return False
        cached = self._cal.get(market)
        if cached and time.time() - cached[0] < (3600 if cached[1] is not None else 300):
            spans = cached[1]
        else:
            try:
                spans = calendar_sessions(self._get(f"/api/v1/market-calendar/{market}"))
            except Exception:
                spans = None
            self._cal[market] = (time.time(), spans)
        if spans is not None:
            now = datetime.now(KST)
            return any(start <= now < end for start, end in spans)
        now = datetime.now(KST if market == "KR" else ET)
        in_session = session_now(now) if market == "KR" else us_session_now(now)
        return in_session and now.weekday() < 5

    def is_open_for(self, symbol: str) -> bool:
        return self.is_open(C.market_of(symbol))

    def candles(self, symbol: str, n: int = 60, interval: str = "1d") -> list[dict]:
        body = self._get("/api/v1/candles", symbol=symbol, interval=interval, count=n,
                         adjusted="true")
        node = body.get("result", body)
        rows = node.get("candles", []) if isinstance(node, dict) else []
        out = []
        for row in rows:
            close = row.get("close", row.get("closePrice"))
            if close is None:
                continue
            def f(*keys, default=close):
                for k in keys:
                    if row.get(k) is not None:
                        return float(row[k])
                return float(default)
            stamp = str(row.get("timestamp") or row.get("date") or "")
            out.append({
                "date": stamp[:10] if interval == "1d" else stamp,   # 분봉은 봉이 끝난 시각까지 둔다
                "open": f("open", "openPrice"),
                "high": f("high", "highPrice"),
                "low": f("low", "lowPrice"),
                "close": float(close),
                "volume": f("volume", default=0),
            })
        out.sort(key=lambda c: c["date"])  # 토스는 최신→과거로 준다
        return out[-n:]

    def session_bars(self, symbol: str) -> list[dict]:
        """지금 열린 정규장의 1분봉, 과거→최신. 장이 닫혔거나 개장 시각을 모르면 빈 목록이다.

        토스 분봉에는 프리마켓·전날 봉도 섞여 온다. 그 봉으로 재면 밤사이 갭이 장중 흐름으로 보인다.
        """
        market = C.market_of(symbol)
        if not self.is_open(market):
            return []
        now = datetime.now(KST)
        spans = self._cal.get(market, (0, None))[1] or []
        start = next((a for a, b in spans if a <= now < b), None)
        if start is None:
            return []                 # 달력 없이 시각으로만 열렸다고 본 경우 — 개장 시각을 추측하지 않는다
        return [b for b in self.candles(symbol, 200, interval="1m")   # 한 번에 200봉 = 3시간 20분
                if datetime.fromisoformat(b["date"]) > start]

    def prices(self, symbols: list[str]) -> dict[str, float]:
        body = self._get("/api/v1/prices", symbols=",".join(symbols))
        rows = body.get("prices") or body.get("result") or []
        return {r.get("symbol"): float(r.get("lastPrice") or r.get("close") or
                                         r.get("price") or 0) for r in rows}

    def price(self, symbol: str) -> float:
        return self.prices([symbol]).get(symbol, 0.0)

    def advance(self) -> bool:
        return False

    def trade_stream(self) -> "TossTradeStream | None":
        """실시간 체결 구독. websockets 가 없으면 None — 감시는 REST 폴링으로 물러난다."""
        try:
            import websockets.sync.client  # noqa: F401
        except ImportError:
            return None
        return TossTradeStream(self._auth)


def _ws_connect(url: str, headers: dict):
    from websockets.sync.client import connect
    return connect(url, additional_headers=headers, open_timeout=10)


class TossTradeStream:
    """토스 실시간 체결(웹소켓 `trade:{kr|us}`). 체결이 날 때마다 (종목, 체결가) 를 내준다.

    구독은 선언형이다 — 보내는 JSON 배열 하나가 현재 구독 전체다(빈 배열 = 전체 해제).
    구독 직후 첫 시세는 오지 않으므로 시작가는 호출부가 REST 로 잡는다.
    서버는 클라이언트가 180 초 조용하면 끊는다 — 60 초마다 텍스트 PING 을 보낸다.
    """
    PING_EVERY = 60

    def __init__(self, auth, connect=None):
        self._auth, self._connect = auth, connect or _ws_connect
        self.ws, self.subscribed, self._token, self._pinged = None, set(), None, 0.0

    def open(self, symbols) -> None:
        self._token = self._auth.token()
        try:
            self.ws = self._connect(C.TOSS_WS, {"Authorization": f"Bearer {self._token}"})
        except Exception as exc:
            # handshake 401 = 다른 곳에서 새 토큰을 받아 이 토큰이 죽었다
            if getattr(getattr(exc, "response", None), "status_code", None) == 401:
                self._auth.drop_token(self._token)
            raise
        self._pinged = time.time()
        self.subscribe(symbols)

    def subscribe(self, symbols) -> None:
        decl = [{"type": f"trade:{m.lower()}",
                 "codes": sorted(s for s in symbols if C.market_of(s) == m)}
                for m in C.MARKETS]
        self.ws.send(json.dumps([d for d in decl if d["codes"]]))
        self.subscribed = set(symbols)

    def next_tick(self, timeout: float) -> tuple[str, float] | None:
        """체결 하나를 기다린다. timeout 안에 없으면 None. 끊기거나 서버가 거절하면 예외."""
        if time.time() - self._pinged >= self.PING_EVERY:
            self.ws.send("PING")
            self._pinged = time.time()
        try:
            raw = self.ws.recv(timeout=timeout)
        except TimeoutError:
            return None
        msg = json.loads(raw)
        kind = msg.get("type")
        if kind == "error":
            code = (msg.get("error") or {}).get("code") or "unknown"
            if code == "auth-revoked":
                self._auth.drop_token(self._token)
            raise ConnectionError(f"토스 웹소켓 {code}")  # 다시 연결하고 다시 선언한다
        if kind == "subscriptions" and msg.get("rejected"):
            from . import journal
            journal.jot("incidents", {"kind": "ws_rejected", "detail": msg["rejected"]})
        topic = str(msg.get("topic") or "")
        if kind != "message" or not topic.startswith("trade:"):
            return None                       # ack · pong
        try:
            return topic.split(":", 2)[2], float((msg.get("data") or {}).get("price") or 0)
        except (IndexError, ValueError):
            return None

    def close(self) -> None:
        try:
            if self.ws is not None:
                self.ws.close()
        except Exception:
            pass
        self.ws, self.subscribed = None, set()


def news(symbol: str, limit: int = 4, ttl: int = 900) -> list[dict]:
    """종목별 뉴스 헤드라인. 수집은 news.py 가 한다 — 뉴스 코드를 한 곳에 둔다.

    네트워크가 죽어도 랩은 멈추지 않는다 — 없으면 없다고 적힌 한 줄이 온다.
    """
    return news_feed.for_symbol(symbol, NAMES.get(symbol, symbol), limit=limit, ttl=ttl)


def feed_open_for(feed, symbol: str) -> bool:
    """종목 시장이 지금 주문 가능한지 피드별 공통 방식으로 묻는다."""
    method = getattr(feed, "is_open_for", None)
    if method:
        return bool(method(symbol))
    return bool(feed.is_open())


@dataclass
class SessionFeed:
    """열린 시장은 실시세, 닫힌 시장은 저장 일봉으로 보여주는 대시보드 피드."""
    live: object
    closed: object
    source: str = "session-aware"

    def _feed(self, symbol: str):
        return self.live if feed_open_for(self.live, symbol) else self.closed

    def candles(self, symbol: str, n: int = 60) -> list[dict]:
        return self._feed(symbol).candles(symbol, n)

    def price(self, symbol: str) -> float:
        return self._feed(symbol).price(symbol)

    def prices(self, symbols: list[str]) -> dict[str, float]:
        active = [s for s in symbols if feed_open_for(self.live, s)]
        inactive = [s for s in symbols if s not in active]
        out = self.closed.prices(inactive)
        out.update(self.live.prices(active))
        return out

    def advance(self) -> bool:
        return False

    def is_open(self) -> bool:
        return self.live.is_open()

    def is_open_for(self, symbol: str) -> bool:
        return feed_open_for(self.live, symbol)


def make_feed(paper: bool = True, live_data: bool = False):
    """모의투자 = 페이퍼 회계 + 실시세. live_data 가 그 조합을 만든다.

    시세는 주문과 같은 토스에서 받는다 (국내·해외). 키가 없으면 합성 시장이다.
    """
    if paper and not live_data:
        return SyntheticFeed()
    return TossFeed() if C.have_broker_keys() else SyntheticFeed()


def observe(feed, symbols: list[str], with_news: bool = True,
            quant_mode: str = "trend") -> list[dict]:
    """brain 에게 넘길 관측 팩. 원자료 + 서술 통계 + 기술지표 + 퀀트 점수 + 헤드라인.

    지표와 점수는 '측정'이지 '판단'이 아니다 — 무엇을 할지는 brain 만 정한다.
    그래서 quant 결과에서 매수/매도 결론(verdict·buy)은 애초에 만들지 않는다.
    """
    def one(sym: str) -> dict:
        bars = feed.candles(sym, 60)
        closes = [b["close"] for b in bars]
        vols = [b["volume"] for b in bars]
        row = {
            "symbol": sym,
            "as_of": bars[-1].get("date", "") if bars else "",
            "market": C.market_of(sym),
            "name": NAMES.get(sym, sym),
            "sector": sectors.of(sym),  # 모르면 빈 문자열. 추측해서 채우지 않는다.
            "closes_60d": [round(c, 1) for c in closes],
            "observed": describe(closes, vols),
            "news": news(sym) if with_news else [],
        }
        try:
            facts = indicators.analyze(bars)
            row["indicators"] = facts
            row["quant"] = quant.measure(facts, mode=quant_mode)
        except Exception as exc:
            # 봉이 모자라면 지표가 안 나온다. 없는 값을 지어내느니 없다고 말한다.
            row["indicators"] = {"unavailable": f"{type(exc).__name__}: {exc}"}
            row["quant"] = {"unavailable": True}
        if hasattr(feed, "session_bars"):    # 분봉을 주는 피드(토스)만 — 백테스트 일봉 피드에는 없다
            try:
                row["intraday"] = intraday(feed.session_bars(sym))
            except Exception as exc:
                row["intraday"] = {"unavailable": f"{type(exc).__name__}: {exc}"}
        return row

    # 종목마다 캔들·뉴스가 각각 네트워크를 탄다. 20종목이면 왕복 40번이라 순차로는 사이클이
    # 분 단위로 늘어난다. 순서는 symbols 그대로 유지한다 — 팩 순서가 흔들리면 기록 비교가 깨진다.
    workers = min(FETCH_WORKERS, len(symbols)) or 1
    if workers == 1:
        return [one(s) for s in symbols]
    with futures.ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, symbols))
