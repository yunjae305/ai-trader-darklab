"""뉴스 판정 (선택). 종목 헤드라인의 톤을 분류기 API 두 곳(Jev · OpenAI Decisions)에 읽힌다.

이것은 측정이지 판단이 아니다 — quant 점수와 같은 자리에 놓인다. 주가가 오를 확률이 아니라
'헤드라인이 어느 쪽으로 읽히나'를 잰 값이고, 믿을지 말지는 brain 이 정한다.

- 키가 하나도 없으면 아무 일도 안 한다: 네트워크도 안 타고 관측 팩에 키도 안 붙인다.
- 라이브 사이클 전용이다. 백테스트·워크포워드·오토리서치는 이 모듈을 부르지 않는다 —
  오늘 헤드라인을 과거 봉에 먹이면 미래를 훔쳐보는 것이다.
- 실패해도 예외를 올리지 않는다. 못 받았으면 못 받았다고 적는다(지어내지 않는다).
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

import requests

from . import config as C

JEV_URL = "https://api.typesafe.ai/v1/systemone"
DECISIONS_URL = "https://api.openai.com/v1/decisions"
TIMEOUT = 20
TTL = 900                       # 뉴스 캐시와 같은 주기 — 같은 헤드라인에 두 번 과금하지 않는다
RETRY_STATUS = {429, 500, 503, 529}
NO_RETRY_CODES = {"insufficient_quota", "billing_hard_limit_reached"}
RETRY_AFTER_CAP = 5.0
WORKERS = int(os.getenv("AI_TRADER_FETCH_WORKERS", "8"))
OPTIONS = ("bullish", "neutral", "bearish")
_TONE = {"bullish": "positive", "neutral": "no clear", "bearish": "negative"}

IMPACT_INSTRUCTIONS = ("Read the news headlines about {name} ({symbol}). Judge only what the "
                       "headlines themselves say, not your own view of the company.")
MATERIAL_INSTRUCTIONS = ("Does at least one headline report a material company-specific event "
                         "(earnings, guidance, M&A, regulatory action, litigation, or a major "
                         "management change) for {name} ({symbol}) itself?")

_CACHE: dict[tuple[str, str], tuple[float, dict]] = {}
_CACHE_LOCK = threading.Lock()


class _Fail(Exception):
    """제공자 한 곳이 답을 못 줬다. 사유는 사람이 읽을 짧은 문장이다."""


def configured() -> list[str]:
    return [p for p, ok in (("jev", C.have_jev()), ("decisions", C.have_decisions())) if ok]


def headlines(row: dict) -> list[str]:
    """판정에 넣을 제목들. 못 받은 뉴스 표시('[news unavailable...]')와 빈 제목은 뺀다."""
    out = []
    for item in row.get("news") or []:
        title = str((item or {}).get("title") or "").strip()
        if title and not title.lower().startswith("[news unavailable"):
            out.append(title)
    return out


def _descriptions(name: str) -> dict[str, str]:
    return {o: f"headlines suggest {_TONE[o]} effect on {name} share price in the next few days"
            for o in OPTIONS}


def _state(symbol: str, name: str, titles: list[str]) -> str:
    return f"Company: {name} ({symbol})\nHeadlines:\n" + "\n".join(f"- {t}" for t in titles)


def _post(url: str, key: str, body: dict) -> dict:
    """한 번 보내고, 일시 장애(429/5xx)면 Retry-After(최대 5초)만큼 쉬고 한 번 더 보낸다."""
    for attempt in (0, 1):
        try:
            resp = requests.post(url, json=body, timeout=TIMEOUT,
                                 headers={"Authorization": f"Bearer {key}"})
        except requests.RequestException as exc:
            raise _Fail(type(exc).__name__) from exc
        if resp.status_code == 200:
            try:
                return resp.json()
            except ValueError as exc:
                raise _Fail("응답이 JSON 이 아니다") from exc
        code = ""
        try:
            err = (resp.json() or {}).get("error") or {}
            code = str(err.get("code") or err.get("type") or "") if isinstance(err, dict) else ""
        except ValueError:
            pass
        if attempt == 0 and resp.status_code in RETRY_STATUS and code not in NO_RETRY_CODES:
            try:
                wait = float(resp.headers.get("Retry-After") or 1)
            except ValueError:
                wait = 1.0
            time.sleep(max(0.0, min(wait, RETRY_AFTER_CAP)))
            continue
        raise _Fail(f"HTTP {resp.status_code}" + (f" {code}" if code else ""))
    raise _Fail("재시도 후에도 실패")  # 도달하지 않는다 — 루프가 항상 return/raise 한다


def _average(variants: list[dict[str, float]]) -> dict[str, float]:
    """순서를 뒤집어 두 번 물은 답의 평균. 선택지 순서 편향을 상쇄한다."""
    return {o: round(sum(v.get(o, 0.0) for v in variants) / len(variants), 3) for o in OPTIONS}


def _summary(model: str, impacts: list[dict[str, float]], material: float | None,
             refused: list[str]) -> dict:
    out: dict = {"model": model}
    if impacts:
        out.update(_average(impacts))
    if material is not None:
        out["material"] = round(material, 3)
    if refused:
        out["refused"] = refused
    if not impacts and material is None:
        raise _Fail("모든 질문을 거부했다")
    return out


def ask_jev(symbol: str, name: str, titles: list[str]) -> dict:
    desc = _descriptions(name)
    instr = IMPACT_INSTRUCTIONS.format(name=name, symbol=symbol)
    body = {"model": C.JEV_MODEL, "state": _state(symbol, name, titles), "questions": {
        "impact_fwd": {"type": "choice", "instructions": instr, "criteria": desc},
        "impact_rev": {"type": "choice", "instructions": instr,
                       "criteria": dict(reversed(list(desc.items())))},
        "material": {"type": "noul",
                     "instructions": MATERIAL_INSTRUCTIONS.format(name=name, symbol=symbol)},
    }}
    resp = _post(JEV_URL, C.TYPESAFE_API_KEY, body)
    answers = resp.get("answers") or {}
    impacts, material, refused = [], None, []
    for qname in ("impact_fwd", "impact_rev", "material"):
        a = answers.get(qname) or {}
        kind = a.get("type")
        if kind == "choice" and isinstance(a.get("probabilities"), dict):
            impacts.append({o: float(a["probabilities"].get(o, 0.0)) for o in OPTIONS})
        elif kind == "noul" and a.get("noul") is not None:
            material = float(a["noul"])
        else:
            refused.append(qname)
    return _summary(resp.get("model") or C.JEV_MODEL, impacts, material, refused)


def ask_decisions(symbol: str, name: str, titles: list[str]) -> dict:
    choices = [{"value": o, "description": d} for o, d in _descriptions(name).items()]
    instr = IMPACT_INSTRUCTIONS.format(name=name, symbol=symbol)
    body = {"model": C.DECISIONS_MODEL, "input": _state(symbol, name, titles), "questions": [
        {"type": "choice", "name": "impact_fwd", "instructions": instr, "choices": choices},
        {"type": "choice", "name": "impact_rev", "instructions": instr,
         "choices": list(reversed(choices))},
        {"type": "predicate", "name": "material",
         "instructions": MATERIAL_INSTRUCTIONS.format(name=name, symbol=symbol)},
    ]}
    resp = _post(DECISIONS_URL, C.OPENAI_API_KEY, body)
    by_name = {a.get("name"): a for a in resp.get("answers") or [] if isinstance(a, dict)}
    impacts, material, refused = [], None, []
    for qname in ("impact_fwd", "impact_rev", "material"):
        a = by_name.get(qname) or {}
        kind = a.get("type")
        if kind == "choice" and isinstance(a.get("probabilities"), list):
            probs = {p.get("value"): float(p.get("probability") or 0.0)
                     for p in a["probabilities"] if isinstance(p, dict)}
            impacts.append({o: probs.get(o, 0.0) for o in OPTIONS})
        elif kind == "predicate" and a.get("probability") is not None:
            material = float(a["probability"])
        else:
            refused.append(qname)   # refusal 이거나 모르는 모양 — 지어내지 않고 빼둔다
    return _summary(resp.get("model") or C.DECISIONS_MODEL, impacts, material, refused)


ASK: dict[str, Callable[[str, str, list[str]], dict]] = {"jev": ask_jev, "decisions": ask_decisions}


def _model(provider: str) -> str:
    return C.JEV_MODEL if provider == "jev" else C.DECISIONS_MODEL


def _cached(provider: str, symbol: str, name: str, titles: list[str]) -> dict:
    """(제공자, 헤드라인 해시) 로 TTL 동안 재사용한다. 실패는 캐시하지 않는다."""
    digest = hashlib.sha1("\n".join([_model(provider), symbol, *titles]).encode()).hexdigest()
    key = (provider, digest)
    now = time.time()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and now - hit[0] < TTL:
            return hit[1]
    try:
        out = ASK[provider](symbol, name, titles)
    except _Fail as exc:
        return {"unavailable": f"{provider}: {exc}"}
    except Exception as exc:   # 응답 모양이 예상과 달라도 사이클을 세우지 않는다
        return {"unavailable": f"{provider}: {type(exc).__name__}: {str(exc)[:80]}"}
    with _CACHE_LOCK:
        if len(_CACHE) > 2000:
            cutoff = time.time() - TTL
            for old_k in [k for k, (ts, _) in _CACHE.items() if ts < cutoff]:
                _CACHE.pop(old_k, None)
        _CACHE[key] = (time.time(), out)
    return out


def combine(results: dict[str, dict]) -> dict:
    """제공자별 답을 하나로. 답한 곳만 평균한다 — 못 받은 곳을 0 으로 채우지 않는다."""
    providers = {p: r for p, r in results.items() if "unavailable" not in r}
    out: dict = {}
    toned = [r for r in providers.values() if "bullish" in r]
    if toned:
        out.update({o: round(sum(r[o] for r in toned) / len(toned), 3) for o in OPTIONS})
    mats = [r["material"] for r in providers.values() if "material" in r]
    if mats:
        out["material"] = round(sum(mats) / len(mats), 3)
    out["providers"] = providers
    if len(toned) == 2:
        out["agree"] = len({max(OPTIONS, key=lambda o: r[o]) for r in toned}) == 1
    out["unavailable"] = [r["unavailable"] for r in results.values() if "unavailable" in r]
    return out


def annotate(observations: list[dict]) -> list[dict]:
    """관측 팩에 news_judgment 를 붙인 새 목록. 제공자가 없으면 받은 목록을 그대로 돌려준다.

    헤드라인이 없는 종목은 부르지 않고 키도 붙이지 않는다. 행 순서는 그대로 둔다.
    """
    providers = configured()
    if not providers:
        return observations
    jobs = [(i, p, row["symbol"], row.get("name") or row["symbol"], titles)
            for i, row in enumerate(observations)
            if (titles := headlines(row)) for p in providers]
    if not jobs:
        return observations
    with ThreadPoolExecutor(max_workers=min(WORKERS, len(jobs))) as pool:
        answers = list(pool.map(lambda j: _cached(*j[1:]), jobs))
    per_row: dict[int, dict[str, dict]] = {}
    for (i, p, *_), ans in zip(jobs, answers):
        per_row.setdefault(i, {})[p] = ans
    return [{**row, "news_judgment": combine(per_row[i])} if i in per_row else row
            for i, row in enumerate(observations)]
