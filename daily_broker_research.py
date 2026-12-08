"""Collect all entries in the monitored public broker report listings by date."""

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests

from broker_research_sources import BROKERS, DIRECT, ListingError, hankyung, report_files, walk_pages
from ext_dir import ROOT, STAGE, data_dir


KST = timezone(timedelta(hours=9))
DEFAULT_OUT = Path("D:/주식 자료실/증권사 직접 리서치")
DEFAULT_STATE = ROOT / "broker_research_state"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0.0.0 Safari/537.36"
DIRECT_STATUS = {
    "DB증권": "공식 전체 목록 공동인증서 로그인 필요",
    "KB증권": "공식 전체 목록 로그인 필요",
    "LS증권": "공식 기업분석 목록 계좌 고객 로그인 필요",
    "NH투자증권": "기존 NH 수집기·보관 폴더 별도 운영, 신규 수집기에서 직접 수집 미확인",
    "한국투자증권": "기존 한투 수집기·보관 폴더 별도 운영",
    "삼성증권": "공개 목록은 평일 07:30~20:00만 열림",
    "현대차증권": "공식 목록 점검 화면으로 직접 수집 미확인",
    "신영증권": "공식 공개 목록은 2025-06-09부터, 그 전 리포트는 목록에 없음",
    "메리츠증권": "공개 PDF는 확인, 전체 목록 직접 수집 미확인",
}


class BrowserlessReader:
    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "ko-KR,ko;q=0.9"})
        self.last_request = {}

    def get(self, url, *, method="GET", **kwargs):
        return self.request(method, url, **kwargs)

    def request(self, method, url, **kwargs):
        host = urlsplit(url).netloc
        gap = 4 if host == "consensus.hankyung.com" else 1
        elapsed = time.monotonic() - self.last_request.get(host, 0)
        if elapsed < gap:
            time.sleep(gap - elapsed)
        self.last_request[host] = time.monotonic()
        try:
            response = self.session.request(method, url, timeout=(10, 35), **kwargs)
        except (requests.Timeout, requests.ConnectionError):
            time.sleep(10)  # 흥국 등 작은 사이트가 가끔 응답을 멈춤, 한 번만 다시
            response = self.session.request(method, url, timeout=(10, 60), **kwargs)
        response.raise_for_status()
        return response


@contextmanager
def exclusive_run(folder):
    with (folder / "run.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise RuntimeError("다른 리포트 수집 작업이 실행 중") from error
        yield


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS coverage (
            source TEXT PRIMARY KEY, first_day TEXT NOT NULL, complete_through TEXT
        );
        CREATE TABLE IF NOT EXISTS contents (
            sha256 TEXT PRIMARY KEY, path TEXT NOT NULL UNIQUE
        );
        CREATE TABLE IF NOT EXISTS entries (
            source TEXT NOT NULL, broker TEXT NOT NULL, category TEXT NOT NULL,
            published TEXT NOT NULL, title TEXT NOT NULL, url TEXT NOT NULL,
            PRIMARY KEY (source, url, published, title)
        );
        CREATE TABLE IF NOT EXISTS attachments (
            url TEXT PRIMARY KEY, sha256 TEXT NOT NULL REFERENCES contents (sha256)
        );
    """)


def window_start(db, source, initial, explicit):
    if explicit:
        return explicit
    row = db.execute("SELECT first_day, complete_through FROM coverage WHERE source = ?", (source,)).fetchone()
    if not row:
        db.execute("INSERT INTO coverage (source, first_day) VALUES (?, ?)", (source, initial.isoformat()))
        db.commit()
        return initial
    if row[1]:
        return min(initial, date.fromisoformat(row[1]) - timedelta(days=2))
    return date.fromisoformat(row[0])


def output_dir(configured):
    if configured != DEFAULT_OUT:
        return configured
    if not configured.parent.is_dir():
        return STAGE / configured.name
    configured.mkdir(exist_ok=True)
    return data_dir(configured)


def safe_part(value, maximum=110):
    value = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", value).strip(" .")[:maximum].rstrip(" .")
    if not value or re.fullmatch(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", value):
        return "_" + value
    return value


def file_suffix(data):
    if data.startswith(b"%PDF-") and b"%%EOF" in data[-4096:]:
        return ".pdf"
    if data.startswith(b"\x89PNG\r\n\x1a\n") and b"IEND" in data[-16:]:
        return ".png"
    if data.startswith(b"\xff\xd8\xff") and data.endswith(b"\xff\xd9"):
        return ".jpg"
    if data.startswith(b"BM") and int.from_bytes(data[2:6], "little") == len(data):
        return ".bmp"  # 흥국 일부 리포트는 본문 그림(BMP)만 올라옴
    raise ListingError("PDF·이미지 원문이 아닌 응답 또는 불완전한 파일")


def store_attachment(db, get, out, report, url):
    if db.execute("SELECT 1 FROM attachments WHERE url = ?", (url,)).fetchone():
        return False
    payload = get(url, headers={"Referer": report.url}).content
    suffix = file_suffix(payload)
    digest = hashlib.sha256(payload).hexdigest()
    existing = db.execute("SELECT path FROM contents WHERE sha256 = ?", (digest,)).fetchone()
    if not existing:
        filename = f"{report.published} {safe_part(report.title)} [{digest[:16]}]{suffix}"
        relative = Path(safe_part(report.broker), safe_part(report.category), str(report.published.year), filename)
        target = out / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                raise ListingError(f"기존 파일과 이름 충돌 {target.name}")
        else:
            with tempfile.NamedTemporaryFile(dir=target.parent, suffix=".part", delete=False) as temp:
                temp_path = Path(temp.name)
                try:
                    temp.write(payload)
                    temp.close()
                    temp_path.replace(target)
                finally:
                    temp_path.unlink(missing_ok=True)
        db.execute("INSERT INTO contents (sha256, path) VALUES (?, ?)", (digest, relative.as_posix()))
    db.execute("INSERT INTO attachments (url, sha256) VALUES (?, ?)", (url, digest))
    db.commit()
    return not existing


def collect_source(db, reader, source, since, until, out, list_only):
    if source == "hankyung":
        load = lambda page: hankyung(reader.get, page, since, until)
    else:
        _, scraper, settings = DIRECT[source]
        load = lambda page: scraper(reader.get, page, *settings)
    summary = {"source": source, "from": str(since), "to": str(until),
               "listed": 0, "saved": 0, "known": 0, "failed": 0, "brokers": {}, "errors": []}
    try:
        for report in walk_pages(load, since, until, use_cutoff=source != "hankyung"):
            if report.broker not in BROKERS:
                continue
            summary["listed"] += 1
            summary["brokers"][report.broker] = summary["brokers"].get(report.broker, 0) + 1
            if list_only:
                continue
            key = (source, report.broker, report.category, str(report.published), report.title, report.url)
            if db.execute("SELECT 1 FROM entries WHERE source=? AND url=? AND published=? AND title=?",
                          (source, report.url, str(report.published), report.title)).fetchone():
                summary["known"] += 1
                continue
            try:
                for url in report_files(reader.get, report):
                    summary["saved"] += int(store_attachment(db, reader.get, out, report, url))
                db.execute("INSERT INTO entries VALUES (?,?,?,?,?,?)", key)
                db.commit()
            except (requests.RequestException, ListingError, OSError, ValueError) as error:
                summary["failed"] += 1
                summary["errors"].append({"report": report.title, "url": report.url, "error": str(error)})
    except (requests.RequestException, ListingError, OSError, ValueError, KeyError) as error:
        summary["list_error"] = str(error)
    if not list_only and not summary["failed"] and "list_error" not in summary:
        db.execute("""
            INSERT INTO coverage VALUES (?, ?, ?)
            ON CONFLICT(source) DO UPDATE SET complete_through = excluded.complete_through
            WHERE coverage.complete_through IS NULL OR coverage.complete_through < excluded.complete_through
        """, (source, str(since), str(until)))
        db.commit()
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    return summary


def write_summary(state, name, summary):
    temp = state / f"{name}.tmp"
    temp.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(state / f"{name}.json")


def run_sources(db, reader, selected, initial, until, args, out):
    summary = {"checked_at": datetime.now(KST).isoformat(timespec="seconds"), "output": str(out),
               "sources": [], "official_list_limitations": DIRECT_STATUS,
               "monitored_brokers": sorted(BROKERS), "working_on": None}
    for source in selected:
        if args.resume:
            coverage = db.execute("SELECT first_day, complete_through FROM coverage WHERE source=?",
                                  (source,)).fetchone()
            if coverage and coverage[0] == str(args.since) and coverage[1] == str(until):
                summary["sources"].append({"source": source, "resumed_complete": True,
                                           "from": str(args.since), "to": str(until), "failed": 0})
                continue
        summary["working_on"] = source
        write_summary(args.state, "progress", summary)
        since = window_start(db, source, initial, args.since)
        result = collect_source(db, reader, source, since, until, out, False)
        summary["sources"].append(result)
    summary["checked_at"] = datetime.now(KST).isoformat(timespec="seconds")
    summary["working_on"] = None
    write_summary(args.state, "progress", summary)
    write_summary(args.state, "last_run", summary)
    return summary["sources"]


def main():
    if sys.stdout is not None:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", type=date.fromisoformat)
    parser.add_argument("--until", type=date.fromisoformat)
    parser.add_argument("--only", nargs="+", choices=[*DIRECT, "hankyung"])
    parser.add_argument("--list-only", action="store_true")
    parser.add_argument("--resume", action="store_true", help="지정한 전체 기간을 이미 끝낸 출처는 건너뜀")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    args = parser.parse_args()
    today = datetime.now(KST).date()
    until = args.until or today
    initial = until - timedelta(days=3)
    if (args.since or initial) > until:
        parser.error("--since 날짜는 --until 날짜 이후일 수 없음")
    if args.resume and (not args.since or not args.until or args.list_only):
        parser.error("--resume은 실제 수집과 --since 및 --until이 필요함")
    selected = args.only or [*DIRECT, "hankyung"]
    reader = BrowserlessReader()
    if args.list_only:
        results = [collect_source(None, reader, source, args.since or initial, until, None, True)
                   for source in selected]
    else:
        args.state.mkdir(parents=True, exist_ok=True)
        with exclusive_run(args.state), closing(sqlite3.connect(args.state / "manifest.sqlite3")) as db:
            initialize(db)
            out = output_dir(args.out)
            results = run_sources(db, reader, selected, initial, until, args, out)
    return int(any(r["failed"] or "list_error" in r for r in results))


if __name__ == "__main__":
    sys.exit(main())
