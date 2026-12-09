"""일별 장 마감 후 시세·벤치마크 데이터를 원자적으로 최신화하는 스크립트 (Oracle cron 전용).

- 기존 data/bars_1d.parquet 의 전 종목 최근 10일 일봉을 받아 최신 일자로 병합·중복제거 후
  임시 파일 → os.replace 로 원자 교체한다 (대시보드/백테스트가 반쪽 파일을 읽지 않게 한다).
- 벤치마크(^KS11, ^GSPC)도 함께 원자 갱신한다.
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pandas as pd
import yfinance as yf

from ai_trader import benchmark, config as C

DATA = C.ROOT / "data"
PARQUET = DATA / "bars_1d.parquet"


def _atomic_to_parquet(df: pd.DataFrame, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(f".tmp.{os.getpid()}.parquet")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, target)


def refresh_bars() -> int:
    if not PARQUET.exists():
        print("[refresh] bars_1d.parquet 없음 — 건너뜀")
        return 0
    old = pd.read_parquet(PARQUET)
    old["ts"] = pd.to_datetime(old["ts"], utc=True)
    tickers = sorted(old["ticker"].dropna().unique().tolist())
    if not tickers:
        return 0

    raw = yf.download(tickers, period="14d", interval="1d", progress=False,
                      auto_adjust=False, group_by="ticker", threads=True)
    new_rows = []
    for t in tickers:
        try:
            sub = raw[t] if len(tickers) > 1 else raw
            sub = sub.dropna(subset=["Close"])
            for idx, r in sub.iterrows():
                c = float(r["Close"])
                if c <= 0:
                    continue
                new_rows.append({
                    "ts": pd.Timestamp(idx).tz_localize("UTC") if pd.Timestamp(idx).tzinfo is None else pd.Timestamp(idx).tz_convert("UTC"),
                    "ticker": t,
                    "open": float(r["Open"]) if pd.notna(r["Open"]) else c,
                    "high": float(r["High"]) if pd.notna(r["High"]) else c,
                    "low": float(r["Low"]) if pd.notna(r["Low"]) else c,
                    "close": c,
                    "volume": float(r["Volume"]) if pd.notna(r["Volume"]) else 0.0,
                })
        except Exception:
            continue

    if not new_rows:
        print("[refresh] 신규 일봉 없음 — 기존 파일 유지")
        return 0

    fresh = pd.DataFrame(new_rows)
    merged = (pd.concat([old, fresh], ignore_index=True)
              .sort_values(["ticker", "ts"])
              .drop_duplicates(subset=["ticker", "ts"], keep="last")
              .reset_index(drop=True))
    _atomic_to_parquet(merged, PARQUET)
    last_d = str(merged["ts"].max())[:10]
    print(f"[refresh] bars_1d.parquet 갱신 완료: {len(tickers)}종목 · {len(merged):,}봉 (최신 {last_d})")
    return len(new_rows)


def refresh_benchmarks() -> None:
    for sym in ("^KS11", "^GSPC"):
        try:
            df = benchmark.fetch_index(sym, period="10y")
            print(f"[refresh] {sym}: {len(df):,}봉 (최신 {str(df['ts'].max())[:10]})")
        except Exception as exc:
            print(f"[refresh] {sym} 실패: {type(exc).__name__}: {exc}")


def main() -> int:
    t0 = time.time()
    refresh_bars()
    refresh_benchmarks()
    print(f"[refresh] 완료 ({time.time() - t0:.1f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
