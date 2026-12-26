"""진입 계획 검증과 분석 리포트의 5·20거래일 성과 복기."""

import argparse
import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from zoneinfo import ZoneInfo


PLAN_PREFIX = "TRADE_PLAN_JSON:"
BUY_VERDICTS = {"적극 매수", "분할 매수"}
VERDICTS = BUY_VERDICTS | {"관망", "비중 축소", "매도"}
SELL_VERDICTS = {"비중 축소", "매도"}
DB_PATH = Path(__file__).resolve().parent / "data" / "stock_trade_review.sqlite3"
HORIZONS = (5, 20)
MARKETS = {
    "US": ("America/New_York", "^GSPC"),
    "KR": ("Asia/Seoul", "^KS11"),
}


def positive_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if value > 0 and math.isfinite(value) else None
    except OverflowError:
        return None


def parse_strategy(text):
    """PDF에 표시할 본문과 마지막 한 줄의 구조화된 계획을 분리한다."""
    lines = (text or "").splitlines()
    tagged = [line.strip()[len(PLAN_PREFIX):].strip() for line in lines
              if line.strip().startswith(PLAN_PREFIX)]
    narrative = "\n".join(line for line in lines if not line.strip().startswith(PLAN_PREFIX))
    if len(tagged) != 1:
        return narrative, {}
    try:
        plan = json.loads(tagged[0])
    except (ValueError, RecursionError):
        return narrative, {}
    if not isinstance(plan, dict):
        return narrative, {}
    verdict = plan.get("verdict")
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        return narrative, {}
    return narrative, plan


def check_plan(plan, quote, account_equity=None, risk_pct=None):
    verdict = plan.get("verdict")
    if verdict not in VERDICTS:
        return "검토 필요", ["전략가의 구조화된 판정을 확인할 수 없습니다."]
    if verdict not in BUY_VERDICTS:
        return "진입 점검 대상 아님", []

    entry = positive_number(plan.get("entry_price"))
    stop = positive_number(plan.get("stop_price"))
    market_price = positive_number(quote.get("price"))
    currency = quote.get("currency")
    reasons = []
    if market_price is None or currency not in ("KRW", "USD"):
        reasons.append("현재가 또는 통화 확인이 필요합니다.")
    if entry is None or stop is None or stop >= entry:
        reasons.append("진입가와 손절가를 확인하세요. 0 < 손절가 < 진입가가 필요합니다.")
    elif market_price is not None and market_price <= stop:
        reasons.append("현재가가 계획한 손절가 이하입니다.")
    if not isinstance(plan.get("entry_condition"), str) or not plan["entry_condition"].strip():
        reasons.append("진입 조건이 없습니다.")
    if (positive_number(account_equity) is None or positive_number(risk_pct) is None
            or risk_pct > 100):
        reasons.append("주문 수량을 점검하려면 계좌 평가금액과 거래당 위험 한도를 입력하세요.")
    if reasons:
        return "검토 필요", reasons

    equity = Decimal(str(account_equity))
    budget = Fraction(equity) * Fraction(Decimal(str(risk_pct))) / 100
    price = Decimal(str(entry))
    per_share_risk = price - Decimal(str(stop))
    quantity = min(budget // Fraction(per_share_risk), Fraction(equity) // Fraction(price))
    if not quantity:
        return "검토 필요", ["입력된 한도에서는 1주도 배정할 수 없습니다."]
    return "기본 점검 통과", [
        f"계산 수량 {quantity:,}주 | 진입가 {entry:,.2f} | 손절가 {stop:,.2f} {currency}",
        f"손절가 기준 계획 손실액 {per_share_risk * quantity:,.2f} {currency}",
        "계산에는 수수료와 실제 체결가 차이가 반영되지 않습니다.",
    ]


def open_journal(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS signals (
                report_id TEXT PRIMARY KEY,
                published_at TEXT NOT NULL,
                ticker TEXT NOT NULL,
                market TEXT NOT NULL,
                verdict TEXT NOT NULL,
                snapshot_price REAL,
                currency TEXT,
                gate_status TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS outcomes (
                report_id TEXT NOT NULL,
                horizon INTEGER NOT NULL,
                baseline_date TEXT NOT NULL,
                target_date TEXT NOT NULL,
                return_pct REAL NOT NULL,
                PRIMARY KEY (report_id, horizon)
            );
        """)
    except sqlite3.Error:
        db.close()
        raise
    return db


def record_signal(result, path=DB_PATH):
    ticker = result["stock"].get("yf_ticker")
    verdict = result.get("trade_verdict")
    if not ticker or verdict not in VERDICTS:
        return False
    quote = result["yf"]
    with closing(open_journal(path)) as db, db:
        db.execute(
            "INSERT INTO signals VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(report_id) DO NOTHING",
            (result["report_id"], result["published_at"], ticker,
             "US" if result["stock"]["is_us"] else "KR", verdict,
             positive_number(quote.get("price")), quote.get("currency"),
             result["trade_gate_status"]),
        )
    return True


def history_frame(ticker, start, end):
    import yfinance

    return yfinance.Ticker(ticker).history(
        start=start.isoformat(), end=end.isoformat(), auto_adjust=True, timeout=12,
    )


def review_signals(path=DB_PATH, *, history=history_frame, now=None):
    """리포트 발행 다음 거래일 종가를 기준으로 조정종가 수익률을 기록한다."""
    if not path.exists():
        return [], []
    now = now or datetime.now(timezone.utc)
    with closing(open_journal(path)) as db:
        db.row_factory = sqlite3.Row
        signals = db.execute("SELECT * FROM signals ORDER BY published_at").fetchall()
        outcomes = {
            (row["report_id"], row["horizon"]): row["return_pct"]
            for row in db.execute("SELECT * FROM outcomes")
        }
        pending = [
            row for row in signals
            if any((row["report_id"], n) not in outcomes for n in HORIZONS)
        ]
        errors = []
        for market, (zone, index) in MARKETS.items():
            tz = ZoneInfo(zone)
            today = now.astimezone(tz).date()
            dated = [
                (row, datetime.fromisoformat(row["published_at"]).astimezone(tz).date())
                for row in pending if row["market"] == market
            ]
            if not dated or min(day for _, day in dated) >= today:
                continue
            start = min(day for _, day in dated)
            try:
                sessions = sorted({stamp.date() for stamp in history(index, start, today).index
                                   if stamp.date() < today})
                if not sessions:
                    errors.append(f"{market} 거래일 데이터 없음")
                    continue
            except Exception as exc:
                errors.append(f"{market} 거래일 조회 실패 ({type(exc).__name__})")
                continue

            prices = {}
            for row, published in dated:
                dates = [day for day in sessions if day > published]
                if len(dates) <= min(HORIZONS):
                    continue
                ticker = row["ticker"]
                if ticker not in prices:
                    try:
                        frame = history(ticker, start, today)
                        prices[ticker] = {
                            day.date(): positive_number(value)
                            for day, value in frame["Close"].items()
                        } if not frame.empty else {}
                    except Exception as exc:
                        errors.append(f"{ticker} 종가 조회 실패 ({type(exc).__name__})")
                        prices[ticker] = {}
                baseline = prices[ticker].get(dates[0])
                for n in HORIZONS:
                    key = (row["report_id"], n)
                    if key in outcomes or len(dates) <= n:
                        continue
                    target = prices[ticker].get(dates[n])
                    if baseline is None or target is None:
                        errors.append(f"{ticker} {published} · {n}거래일 종가 누락")
                        continue
                    change = (target / baseline - 1) * 100
                    with db:
                        db.execute("INSERT INTO outcomes VALUES (?, ?, ?, ?, ?) "
                                   "ON CONFLICT(report_id, horizon) DO NOTHING",
                                   (*key, dates[0].isoformat(), dates[n].isoformat(), change))
                    outcomes[key] = change
    rows = [
        (row, *(outcomes.get((row["report_id"], n)) for n in HORIZONS))
        for row in signals
    ]
    return rows, errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    rows, errors = review_signals()
    if not rows:
        print("아직 기록된 분석 판정이 없습니다. 주식 분석 리포트를 먼저 생성하세요.")
        return
    print("기준은 발행 다음 거래일의 조정종가입니다.")
    print("발행 시각(UTC) | 종목 | 모델 판정 | 분석 때 수집한 가격 | 점검 | 5거래일 | 20거래일")
    for row, change5, change20 in rows:
        changes = [f"{value:+.2f}%" if value is not None else "미확정"
                   for value in (change5, change20)]
        snapshot = row["snapshot_price"]
        price = f"{snapshot:,.2f} {row['currency'] or ''}".rstrip() if snapshot else "미확인"
        print(f"{row['published_at'][:16]} | {row['ticker']} | {row['verdict']} | "
              f"{price} | {row['gate_status']} | {' | '.join(changes)}")
    print("\n판정별 집계 (표본 수, 평균 종목 수익률, 방향 일치)")
    for verdict in ("적극 매수", "분할 매수", "관망", "비중 축소", "매도"):
        for column, horizon in enumerate(HORIZONS, 1):
            changes = [item[column] for item in rows
                       if item[0]["verdict"] == verdict and item[column] is not None]
            if not changes:
                continue
            direction = ""
            if verdict in BUY_VERDICTS:
                direction = f", 상승 {sum(value > 0 for value in changes)}/{len(changes)}"
            elif verdict in SELL_VERDICTS:
                direction = f", 하락 {sum(value < 0 for value in changes)}/{len(changes)}"
            print(f"  {verdict} | {horizon}거래일 | {len(changes)}건, "
                  f"평균 {sum(changes) / len(changes):+.2f}%{direction}")
    for error in errors:
        print(f"  [확인] {error}")


if __name__ == "__main__":
    main()
