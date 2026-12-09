"""시장 국면(regime) 태그 — 측정이지 판단이 아니다.

국면은 주어진 종가만으로 잰다. 그날까지의 봉만 받으므로 미래를 볼 수 없고,
LLM 이 외운 역사("2022년은 하락장이었다")에도 기대지 않는다. 라이브·합성·토스 재생·
과거 재생 모두 관측 팩의 closes_60d 로 같은 계산을 한다.

국면은 학습과 검증의 축이다:
- policy.md 의 "국면별 퀀트 모드" 표가 국면마다 퀀트 대역의 관점(trend/dip/none)을 정한다.
- backtest 는 국면별 성과(by_regime)를 내고, autoresearch 는 한 국면을 망친 개선을 받지 않는다.
- walkforward 는 학습 구간에 없던 국면이 블라인드·실전에 나오면 경고한다.
"""
from __future__ import annotations

import math
import re

# ── 측정 정의 (매매 규칙이 아니다) ─────────────────────────────────────────
# 아래 값은 "추세/횡보, 고변동/저변동을 무엇으로 부를지"의 정의다. 무엇을 사고팔지는
# 정하지 않는다. 바꾸면 과거 기록의 국면 이름이 달라지므로 기록 비교가 깨진다.
ER_BARS = 20             # 효율비(Kaufman ER)와 20봉 수익률을 재는 봉 수
ER_TREND_MIN = 0.30      # ER 이 이 이상이면 방향이 있는 구간(up/down), 아래면 range
VOL_SHORT_BARS = 20      # 최근 실현 변동성 (일간 수익률 20개)
VOL_LONG_BARS = 60       # 기준 변동성 (60봉 = 일간 수익률 59개)
VOL_HIGH_RATIO = 1.25    # 최근/기준 변동성 비가 이 이상이면 high
VOL_LOW_RATIO = 0.80     # 이 이하이면 low
MIN_BARS = VOL_LONG_BARS  # 이보다 짧으면 unknown — 짧은 창으로 대신 재지 않는다

TRENDS = ("up", "down", "range")
VOLS = ("high", "normal", "low")
POLICY_HEADING = "## 국면별 퀀트 모드"
POLICY_FENCE = "regime-modes"
TABLE_MODES = ("trend", "dip", "none", "hold")   # quant.MODES + 신규매수중단(none) + 매수·퀀트매도중단(hold, 손절만 작동)
DEFAULT_MODE = "trend"                    # 표가 없거나 틀린 줄은 오늘과 같은 동작


def _unknown(reason: str) -> dict:
    return {"label": "unknown", "reason": reason}


def _stdev(xs: list[float]) -> float:
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


def classify(closes: list[float]) -> dict:
    """주어진 종가만으로 국면을 잰다. 마지막 MIN_BARS 봉만 쓴다."""
    try:
        xs = [float(c) for c in closes][-MIN_BARS:]
    except (TypeError, ValueError):
        return _unknown("종가가 숫자가 아니다")
    if len(xs) < MIN_BARS:
        return _unknown(f"종가 {len(xs)}개 < {MIN_BARS}개")
    if any(not math.isfinite(c) or c <= 0 for c in xs):
        return _unknown("0 이하이거나 유한하지 않은 종가")

    tail = xs[-(ER_BARS + 1):]
    path = sum(abs(tail[i] - tail[i - 1]) for i in range(1, len(tail)))
    er = abs(tail[-1] - tail[0]) / path if path > 0 else 0.0
    ret20 = (tail[-1] / tail[0] - 1) * 100
    trend = ("up" if ret20 > 0 else "down") if er >= ER_TREND_MIN else "range"

    rets = [xs[i] / xs[i - 1] - 1 for i in range(1, len(xs))]
    vol_long = _stdev(rets) * 100
    vol_short = _stdev(rets[-VOL_SHORT_BARS:]) * 100
    if vol_long < 1e-9:   # 수익률이 일정하면 비율은 부동소수 잡음이다
        ratio, vol = 1.0, "normal"
    else:
        ratio = vol_short / vol_long
        vol = "high" if ratio >= VOL_HIGH_RATIO else "low" if ratio <= VOL_LOW_RATIO else "normal"
    return {"label": f"{trend}/{vol}", "trend": trend, "vol": vol,
            "er": round(er, 3), "ret20_pct": round(ret20, 2),
            "vol20_pct": round(vol_short, 3), "vol_ratio": round(ratio, 3)}


def market(observations: list[dict]) -> dict:
    """유니버스 동일가중 합성 지수의 국면. 각 종목 closes_60d 를 첫 값으로 나눠 평균한다.

    길이가 가장 긴(=전 구간이 있는) 종목만 쓴다. 상장이 늦어 짧은 종목을 섞으면
    합성 지수의 날짜가 어긋난다.
    """
    series = [r.get("closes_60d") or [] for r in observations]
    full = max((len(s) for s in series), default=0)
    usable = [s for s in series if len(s) == full and full and s[0] and s[0] > 0]
    if not usable:
        return {**_unknown("closes_60d 가 있는 종목이 없다"), "symbols": 0}
    composite = [sum(s[i] / s[0] for s in usable) / len(usable) for i in range(full)]
    return {**classify(composite), "symbols": len(usable)}


def annotate(observations: list[dict]) -> dict:
    """종목마다 row["regime"] 을 달고, 시장 국면을 돌려준다."""
    for row in observations:
        row["regime"] = classify(row.get("closes_60d") or [])
    return market(observations)


# ── policy.md 의 국면 → 퀀트 모드 표 ─────────────────────────────────────────

def _valid_key(key: str) -> bool:
    trend, _, vol = key.partition("/")
    return trend in TRENDS and (not vol or vol in VOLS)


def _block(text: str) -> re.Match | None:
    """국면 표 섹션 안의 펜스 블록. group(1) 이 표 본문이고 위치는 text 기준이다."""
    start = (text or "").find(POLICY_HEADING)
    if start < 0:
        return None
    end = text.find("\n## ", start + 1)
    pat = re.compile(r"```" + POLICY_FENCE + r"[ \t]*\n(.*?)```", re.S)
    return pat.search(text, start, end if end > 0 else len(text))


def set_mode(text: str, key: str, mode: str | None) -> str:
    """표의 한 줄만 바꾼다 (mode=None 이면 그 줄을 지운다). 나머지 글자는 그대로 둔다.

    표가 없으면 기본 표(전부 trend)를 끝에 붙인 뒤 바꾼다.
    """
    if _block(text) is None:
        text = (text.rstrip() + f"\n\n{POLICY_HEADING}\n\n```{POLICY_FENCE}\n"
                + "".join(f"{t}: {DEFAULT_MODE}\n" for t in TRENDS) + "```\n")
    m = _block(text)
    rows, done = [], False
    for raw in m.group(1).splitlines():
        k, sep, _ = raw.split("#", 1)[0].partition(":")
        if sep and k.strip().lower() == key:
            if mode and not done:
                rows.append(f"{key}: {mode}")
            done = True
            continue
        rows.append(raw)
    if mode and not done:
        rows.append(f"{key}: {mode}")
    return text[:m.start(1)] + "".join(r + "\n" for r in rows) + text[m.end(1):]


def parse_policy_modes(text: str) -> dict:
    """policy.md 의 국면별 모드 표를 읽는다. 엄격하게 읽고, 틀린 줄은 trend 로 두고 보고한다.

    돌려주는 것: {"found": 표가 있었나, "table": {키: 모드}, "errors": [사유]}
    table 에는 up/down/range 가 항상 있다. "down/high" 같은 세부 키는 적혀 있을 때만 있다.
    """
    table = {t: DEFAULT_MODE for t in TRENDS}
    out = {"found": False, "table": table, "errors": []}
    if (text or "").find(POLICY_HEADING) < 0:
        return out
    m = _block(text)
    if not m:
        out["errors"].append(f"'{POLICY_HEADING}' 섹션에 ```{POLICY_FENCE} 블록이 없다")
        return out
    out["found"] = True
    seen = set()
    for n, raw in enumerate(m.group(1).splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        key, sep, mode = (p.strip().lower() for p in line.partition(":"))
        if not sep or not _valid_key(key):
            out["errors"].append(f"{n}행 '{raw.strip()}': 국면 키를 모른다 — 무시")
            continue
        if key in seen:
            out["errors"].append(f"{n}행 '{key}': 중복 — 앞의 값을 쓴다")
            continue
        seen.add(key)
        if mode not in TABLE_MODES:
            out["errors"].append(f"{n}행 '{key}': 모드 '{mode}' 는 {TABLE_MODES} 가 아니다 — trend")
            mode = DEFAULT_MODE
        table[key] = mode
    for t in TRENDS:
        if t not in seen:
            out["errors"].append(f"'{t}' 행이 없다 — trend")
    return out


def mode_for(table: dict, market_regime: dict | None) -> str:
    """세부 키(down/high) → 추세 키(down) → trend 순으로 찾는다. 국면을 모르면 trend."""
    label = str((market_regime or {}).get("label") or "unknown")
    if label == "unknown":
        return DEFAULT_MODE
    return table.get(label) or table.get(label.split("/")[0]) or DEFAULT_MODE


# ── 국면별 성과 ──────────────────────────────────────────────────────────

def segment_stats(curve: list[float], labels: list[str], trades: list[int]) -> dict:
    """하루 수익(curve[i-1]→curve[i])을 전날 국면 labels[i-1] 에 붙인다.

    전날 국면이 그 보유를 고른 조건이기 때문이다. 거래 수는 그날 국면에 붙인다.
    국면마다 그 날들의 수익만 이어 붙인 곡선으로 수익률·낙폭을 잰다.
    """
    out: dict[str, dict] = {}
    for i, lab in enumerate(labels):
        seg = out.setdefault(lab, {"days": 0, "_eq": [1.0], "trades": 0})
        seg["trades"] += trades[i] if i < len(trades) else 0
        if i + 1 < len(curve) and curve[i] > 0:
            seg["days"] += 1
            seg["_eq"].append(seg["_eq"][-1] * curve[i + 1] / curve[i])
    for seg in out.values():
        eq = seg.pop("_eq")
        peak, mdd = eq[0], 0.0
        for v in eq:
            peak = max(peak, v)
            mdd = max(mdd, (peak - v) / peak)
        seg["return_pct"] = round((eq[-1] - 1) * 100, 3)
        seg["max_drawdown_pct"] = round(mdd * 100, 3)
    return out


def flat_metrics(by_regime: dict, prefix: str = "regime") -> dict:
    """mlflow 용 평평한 숫자 키. 'up/high' → 'regime_up_high_return_pct'."""
    return {f"{prefix}_{lab.replace('/', '_')}_{k}": v
            for lab, seg in by_regime.items() for k, v in seg.items()
            if isinstance(v, (int, float))}
