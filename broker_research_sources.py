"""Public report listings used by the daily broker research collector."""

import re
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup


@dataclass(frozen=True)
class Report:
    broker: str
    category: str
    published: date
    title: str
    url: str
    direct: bool = False
    attachments: tuple[str, ...] = ()


class ListingError(RuntimeError):
    pass


def soup(response):
    return BeautifulSoup(response.content, "html.parser", from_encoding=response.encoding
                         if response.encoding not in (None, "ISO-8859-1") else None)


def text(tag):
    return " ".join(tag.stripped_strings)


def date_in(value):
    match = re.search(r"(20\d{2})[.\-/]\s*(\d{1,2})[.\-/]\s*(\d{1,2})", value)
    return date(*map(int, match.groups())) if match else None


BROKERS = {
    "리딩투자증권", "부국증권", "상상인증권", "신영증권", "유화증권", "한양증권", "흥국증권",
    "BNK투자증권", "DB증권", "LS증권", "NH투자증권", "삼성증권", "KB증권", "현대차증권",
    "한국투자증권", "메리츠증권", "토스증권",
}
ALIASES = {
    "DB금융투자": "DB증권", "이베스트투자증권": "LS증권", "이베스트증권": "LS증권",
    "현대차투자증권": "현대차증권", "BNK증권": "BNK투자증권", "NH증권": "NH투자증권",
}


def walk_pages(load, since, until, *, use_cutoff=True):
    previous_pages = set()
    for page in range(1, 2001):  # 삼성은 한 쪽 7건이라 2년치에 1,500쪽 가까이 필요
        reports, more = load(page)
        fingerprint = tuple((r.url, r.title, r.published) for r in reports)
        if (not reports and more and use_cutoff) or (reports and fingerprint in previous_pages):
            raise ListingError(f"목록 페이지 {page}의 다음 글을 확인할 수 없음")
        previous_pages.add(fingerprint)
        yield from (r for r in reports if since <= r.published <= until)
        dates = [r.published for r in reports]
        if not more or (use_cutoff and dates and dates == sorted(dates, reverse=True) and dates[-1] < since):
            return
    raise ListingError("목록이 2000쪽을 넘어 확인이 끝나지 않음")


def leading(get, page):
    url = "https://www.leading.co.kr/news/insight"
    data = soup(get(url, params={"page": page}))
    reports = []
    for card in data.select(".ni-card__link"):
        timestamp = card.select_one("time[datetime]")
        heading = card.select_one("h2")
        category = card.select_one(".ni-category")
        if not all((timestamp, heading, category)):
            raise ListingError("리딩 목록의 제목·날짜·분류 누락")
        reports.append(Report("리딩투자증권", text(category), date.fromisoformat(timestamp["datetime"]),
                              text(heading), urljoin(url, card["href"])))
    if not reports and not data.select_one(".ni-pagination"):
        raise ListingError("리딩 공개 게시판에서 목록을 찾지 못함")
    return reports, bool(data.select_one('.ni-pagination a[aria-label="다음 페이지"][href]'))


def yuhwa(get, page, board, category):
    url = f"https://www.yhs.co.kr/board/list/{board}"
    data = soup(get(url, params={"page": page}))
    reports = []
    for link in data.select(f'a[href^="/board/view/{board}?"]'):
        cells = link.select("time, [datetime]")
        published = date_in(cells[0].get("datetime", text(cells[0]))) if cells else date_in(text(link))
        title_tag = link.select_one('[class*="subject"], [class*="title"]')
        title = text(title_tag) if title_tag else re.sub(r"^\d+\s+|\s+20\d{2}\.\d{2}\.\d{2}$", "", text(link))
        if not published:
            raise ListingError("유화 목록 날짜 누락")
        reports.append(Report("유화증권", category, published, title, urljoin(url, link["href"])))
    pages = [int(text(a)) for a in data.select("a.pagination__page[href]") if text(a).isdigit()]
    last = data.select_one(".pagination__arrow--last[href]")
    more = any(n > page for n in pages) or bool(last and f"page={page}" != urlsplit(last["href"]).query)
    if not reports and not data.select_one(".pagination"):
        raise ListingError("유화 공개 게시판에서 목록을 찾지 못함")
    return reports, more


def bnk(get, page, board, category):
    url = f"https://www.bnkfn.co.kr/research/{board}.jspx"
    data = soup(get(url, params={"bbsId": board, "cmd": "list", "curPage": page}))
    reports = []
    for link in data.select('a[onclick*="viewAction("]'):
        args = re.findall(r"'([^']*)'", link["onclick"])
        row = link.find_parent("tr")
        if len(args) < 3 or row is None:
            continue
        published = date_in(text(row))
        if not published:
            raise ListingError("BNK 목록 날짜 누락")
        reports.append(Report("BNK투자증권", category, published, text(link),
                              urljoin(url, f"{args[-2]}/{args[-1]}"), True))
    pagination = data.select_one(".pagination")
    pages = re.findall(r"(?:goPage|fn_search)\(\s*['\"]?(\d+)", str(pagination))
    if not reports and not pagination:
        raise ListingError("BNK 공개 게시판에서 목록을 찾지 못함")
    return reports, any(int(p) > page for p in pages)


def heungkuk(get, page, board, category):
    url = f"https://www.heungkuksec.co.kr/research/{board}/list.do"
    data = soup(get(url, params={"paging.currPage": page}))
    reports = []
    for link in data.select('table.data_list_x a[onclick*="nav.go"]'):
        match = re.search(r"key=(\d+)", link["onclick"])
        row = link.find_parent("tr")
        columns = row.select("td") if row else []
        if not match or len(columns) < 4:
            continue
        raw = text(columns[-2])
        published = date_in(raw) or datetime.strptime(raw, "%a %b %d %H:%M:%S KST %Y").date()
        reports.append(Report("흥국증권", category, published, text(link),
                              urljoin(url, f"view.do?key={match[1]}")))
    pages = [a["page"] for a in data.select("a[page]") if a["page"].isdigit()]
    if not reports and not data.select_one("table.data_list_x"):
        raise ListingError("흥국 공개 게시판에서 목록을 찾지 못함")
    return reports, any(int(p) > page for p in pages)


SANGSANG = "https://www.sangsanginib.com"


def sangsang_params(code, page):
    return {"cmsCd": code, "pageNum": page, "rowNum": 10, "startRow": (page - 1) * 10,
            "sdt": "", "edt": "", "src": "all"}


def sangsang(get, page, board, code, category):
    url = f"{SANGSANG}/research/{board}/{board}View"
    result = get(f"{SANGSANG}/notice/getNoticeList", method="POST", data=sangsang_params(code, page),
                 headers={"Referer": url, "X-Requested-With": "XMLHttpRequest"}).json()[0]
    reports = []
    for row in result["getNoticeList"]:
        published = date_in(row["REGDT"])
        if not published:
            raise ListingError("상상인 목록 날짜 누락")
        reports.append(Report("상상인증권", category, published, row["TITLE"], f"{url}#{code}/{row['NT_NO']}"))
    return reports, page * 10 < int(result["getCount"])


def hanyang(get, page, number, category):
    host = "https://www.hygood.co.kr"
    board = f"00000000-0000-0000-0000-00000900000{number}"
    result = get(f"{host}/api/v1/web/boards/{board}/posts", params={"page": page - 1, "size": 20}).json()
    if not result.get("success") or not isinstance(result.get("data"), list):
        raise ListingError("한양 공개 목록 응답을 해석할 수 없음")
    reports = []
    for row in result["data"]:
        published = date.fromisoformat((row.get("announcedDate") or row["createdDate"])[:10])
        files = tuple(urljoin(host, item["url"]) for item in (row.get("attachments") or []))
        reports.append(Report("한양증권", category, published, row["title"],
                              f"{host}/board/{board}/{row['postUuid']}", attachments=files))
    return reports, len(reports) == 20


def hankyung(get, page, since, until):
    url = "https://consensus.hankyung.com/analysis/list"
    data = soup(get(url, params={"sdate": since.isoformat(), "edate": until.isoformat(),
                                 "now_page": page, "pagenum": 80}))
    table = next((t for t in data.select("table") if "제공출처" in text(t)), None)
    if table is None:
        raise ListingError("한경 리포트 테이블 없음")
    reports = []
    raw_count = 0
    for row in table.select("tbody tr"):
        link = row.select_one('a[href*="/analysis/downpdf?"]')
        columns = row.select("td")
        if not link or len(columns) < 5:
            continue
        raw_count += 1
        broker = text(columns[4])
        broker = ALIASES.get(broker, broker)
        published = date_in(text(columns[0]))
        if not published:
            raise ListingError("한경 목록 날짜 누락")
        reports.append(Report(broker, text(columns[1]), published, text(link), urljoin(url, link["href"]), True))
    if not raw_count and not re.search(r"(?:없습니다|없음|존재하지)", text(table)):
        raise ListingError("한경 목록이 비었으며 빈 목록 안내를 찾지 못함")
    return reports, raw_count == 80


def openreport(get, page, board, source_column):
    url = f"https://www.openreport.kr/{board}.jsp"
    response = get(url, params={"cPage": page})
    data = soup(response)
    reports = []
    for link in data.select('a[href^="/openReportDisk/"]'):
        row = link.find_parent("tr")
        columns = row.find_all("td", recursive=False) if row else []
        if len(columns) <= source_column:
            raise ListingError("OpenReport 발간사 열 누락")
        broker = text(columns[source_column])
        published = date_in(text(columns[0]))
        if not published:
            raise ListingError("OpenReport 목록 날짜 누락")
        reports.append(Report(ALIASES.get(broker, broker), text(columns[1]), published, text(link),
                              urljoin(url, link["href"]), True))
    pages = [re.search(r"[?&]cPage=(\d+)", link["href"]) for link in data.select('a[href*="cPage="]')]
    more = any(match and int(match[1]) > page for match in pages)
    if not reports and not data.select_one("table"):
        raise ListingError("OpenReport 리포트 목록 없음")
    return reports, more


def toss(get, page):
    """토스증권 리서치센터(corp.tossinvest.com/ko/investment-info) 공개 목록 API, 로그인 불필요.
    인사이트·코멘트·English 전부 PDF 첨부(2026-12-06 확인: 286건, 공지 3건 제외)."""
    data = get("https://docs-api.tossinvest.com/api/v1/post/search",
               params={"categoryId": "", "searchTitleKeyword": "", "page": page - 1, "size": 50,
                       "type": "INVESTMENT_INFO"}).json()["result"]
    reports = []
    for item in data["list"]:
        category = item["category"]["categoryName"]
        files = tuple(f["filePath"] for f in item.get("files") or [] if f.get("filePath"))
        if category == "공지 사항" or not files:
            continue
        reports.append(Report("토스증권", category, date.fromisoformat(item["displayDt"][:10]), item["title"],
                              f"https://corp.tossinvest.com/ko/post?type=research-insight&id={item['id']}",
                              attachments=files))
    return reports, page < data["pagingParam"]["totalPageCount"]


def bookook(get, page, board, category):
    """부국증권 리서치 게시판(bookook.co.kr/research), 로그인 불필요, 한 쪽 10건 고정.
    첨부는 /data/files/<게시판>/<연>/<월>/<파일>로 바로 열림(2026-12-07 확인, 기업분석은 2010년부터)."""
    host = "http://www.bookook.co.kr"
    data = soup(get(f"{host}/research/{board}", method="POST",
                    data={"action": "list", "id": "-1", "searchStartCount": (page - 1) * 10,
                          "searchShowRowCount": 10}))
    reports = []
    for row in data.select("tr"):
        link = row.select_one('a[href*="__fileDownload("]')
        cells = row.find_all("td", recursive=False)
        if not link or len(cells) < 3:
            continue
        number, name, folder, month = re.findall(r"'([^']*)'", link["href"])[1:5]
        title = next((text(c) for c in cells if c.select_one("a") and text(c)), "")
        stamp = re.match(r"(\d{4})(\d{2})(\d{2})", name)
        published = date_in(text(row)) or (stamp and date(*map(int, stamp.groups())))
        if not published or not title:
            raise ListingError("부국 목록 날짜·제목 누락")
        path = f"{month}/{name}" if month else name
        reports.append(Report("부국증권", category, published, title,
                              f"{host}/data/files/{folder}/{path}#{number}", True))
    if not reports and not data.select_one("table"):
        raise ListingError("부국 공개 게시판에서 목록을 찾지 못함")
    return reports, len(reports) == 10


SHINYOUNG_BOARDS = {35: "기업분석", 36: "산업분석", 37: "투자전략·경제", 39: "투자전략·경제",
                    111: "투자전략·경제", 40: "중국", 42: "자산배분", 102: "탐방노트"}


def shinyoung(get, page):
    """신영증권 리서치 리포트 전체 목록(로그인 불필요, JSON, 2025-06-09부터).
    원문은 /files/<FILEPATH>로 바로 열림(2026-12-08 확인). 그 전 리포트는 목록에 없고 파일명이 무작위라 못 찾음."""
    host = "https://www.shinyoung.com"
    data = get(f"{host}/Common/selectPaging/research_shinyoungData", method="POST",
               data={"KEYWORD": "", "rows": 100, "page": page}).json()
    if data.get("CODE") != "0000" or "rows" not in data:
        raise ListingError("신영 리서치 목록 응답 이상")
    reports = []
    for row in data["rows"]:
        if not row.get("FILEPATH") or not row.get("TITLE"):
            raise ListingError("신영 목록 파일·제목 누락")
        reports.append(Report("신영증권", SHINYOUNG_BOARDS.get(row["BBSNO"], "기타"),
                              datetime.strptime(row["APPDATE"], "%Y.%m.%d").date(), row["TITLE"],
                              f"{host}/files/{row['FILEPATH']}", True))
    return reports, page * 100 < data.get("total", 0)


SAMSUNG_CODES = {"1010": "투자전략", "1040": "파생", "1050": "경제", "1060": "채권·크레딧",
                 "2010": "기업분석", "2020": "산업분석", "3010": "해외기업", "3020": "해외전략",
                 "4010": "투자전략", "4020": "시황", "4030": "시황"}


def samsung(get, page):
    """삼성증권 리서치 통합검색 목록(로그인 불필요, 한 쪽 7건, 최신순, 2026-12-08 확인).
    평일 07:30~20:00만 열림, 그 밖엔 점검 화면이 와서 목록 오류로 멈춤."""
    host = "https://www.samsungpop.com"
    response = get(f"{host}/sscommon/jsp/search/research/research_pop.jsp", method="POST",
                   data={"startCount": (page - 1) * 7, "range": "A", "startDate": "1970.01.01",
                         "endDate": date.today().strftime("%Y.%m.%d"), "GUBUN": "today",
                         "searchField": "AUTHOR_DF", "query": ""})
    rows = [tr for tr in soup(response).select("table.board tr") if tr.select("td")]
    if not rows:
        raise ListingError("삼성 리서치 목록 없음(이용 시간 07:30~20:00 밖이거나 화면 바뀜)")
    reports = []
    for tr in rows:
        link, cells = tr.select_one("a[href*='fileName=']"), tr.select("td")
        if not link or len(cells) < 3:
            raise ListingError("삼성 목록 줄 형식 바뀜")
        title = re.sub(r"\s*PDF 원문보기\(새창열림\)\s*$", "", link.get("title") or text(link))
        code = link["href"].split("fileName=")[1].split("/")[0]
        reports.append(Report("삼성증권", SAMSUNG_CODES.get(code, code),
                              date.fromisoformat(text(cells[2])), title, urljoin(host, link["href"]), True))
    return reports, len(rows) == 7


DIRECT = {
    "toss": ("토스증권", toss, ()),
    "leading": ("리딩투자증권", leading, ()),
    "yuhwa-company": ("유화증권", yuhwa, ("16", "기업산업")),
    "yuhwa-etf": ("유화증권", yuhwa, ("48", "ETF")),
    "bnk-market": ("BNK투자증권", bnk, ("marketOverview2", "매크로투자전략")),
    "bnk-quant": ("BNK투자증권", bnk, ("economyAnalyse", "계량분석")),
    "bnk-company": ("BNK투자증권", bnk, ("analysingCompany", "기업")),
    "bnk-industry": ("BNK투자증권", bnk, ("analysingIssue", "산업")),
    "heungkuk-market": ("흥국증권", heungkuk, ("market", "데일리")),
    "heungkuk-strategy": ("흥국증권", heungkuk, ("industry", "투자전략")),
    "heungkuk-company": ("흥국증권", heungkuk, ("company", "산업기업")),
    "sangsang-company": ("상상인증권", sangsang, ("enterpriseReport", "CM0079", "기업")),
    "sangsang-market": ("상상인증권", sangsang, ("stockMarket", "CM0078", "투자전략")),
    "sangsang-industry": ("상상인증권", sangsang, ("industryReport", "CM0338", "산업")),
    "hanyang-company": ("한양증권", hanyang, (1, "기업")),
    "hanyang-industry": ("한양증권", hanyang, (2, "산업이슈")),
    "hanyang-credit": ("한양증권", hanyang, (3, "채권크레딧")),
    "bookook-company": ("부국증권", bookook, ("research_5_0", "기업분석")),
    "bookook-yearly": ("부국증권", bookook, ("research_4", "연간전망")),
    "bookook-morning": ("부국증권", bookook, ("research_1", "아침종합자료")),
    "bookook-market": ("부국증권", bookook, ("research_2_0", "주식시황")),
    "bookook-kosdaq": ("부국증권", bookook, ("research_2_1", "코스닥동향")),
    "bookook-futures": ("부국증권", bookook, ("research_2_2", "선물동향")),
    "bookook-portfolio": ("부국증권", bookook, ("research_2_4", "주간포트폴리오")),
    "bookook-indicator": ("부국증권", bookook, ("research_2_5", "시장지표")),
    "bookook-flow": ("부국증권", bookook, ("research_2_6", "투자주체별매매동향")),
    "shinyoung": ("신영증권", shinyoung, ()),
    "samsung": ("삼성증권", samsung, ()),
    "openreport-issues": ("", openreport, ("index", 4)),
    "openreport-company": ("", openreport, ("research", 5)),
}


def report_files(get, report):
    if report.direct:
        return [report.url]
    if report.attachments:
        return list(dict.fromkeys(report.attachments))
    if report.broker == "상상인증권":
        url, record = report.url.split("#", 1)
        code, number = record.split("/", 1)
        params = {**sangsang_params(code, 1), "ntNo": number}
        result = get(f"{SANGSANG}/notice/getNoticeDetail", method="POST", data=params,
                     headers={"Referer": url.replace("View", "Detail"), "X-Requested-With": "XMLHttpRequest"}).json()
        files = result["file"] or []
        pdfs = [item for item in files if item["FNM"].lower().endswith(".pdf")]
        links = []
        for item in pdfs or files:
            extension = item["FNM"].rsplit(".", 1)[-1]
            links.append(f"{SANGSANG}/_upload/attFile/{code}/{code}_{number}_{item['FNO']}.{extension}")
        if not links:
            raise ListingError("공개 원문 첨부 없음")
        return links
    response = get(report.url)
    data = soup(response)
    if report.broker == "리딩투자증권":
        links = [tag["href"] for tag in data.select("a[download][href]")]
    elif report.broker == "유화증권":
        links = [tag["href"] for tag in data.select("a.board-file[href]")]
    elif report.broker == "흥국증권":
        links = [tag["href"] for tag in data.select(".fonts_width_div a[href]") if "download" in tag["href"].lower()]
        links += [tag["src"] for tag in data.select('.fonts_width_div img[src*="/upload/"]')]
        links = [link.replace("http://www.heungkuksec.co.kr/", "https://www.heungkuksec.co.kr/", 1) for link in links]
    else:
        links = []
    if not links:
        raise ListingError("공개 원문 첨부 없음")
    return list(dict.fromkeys(urljoin(response.url, link) for link in links))
