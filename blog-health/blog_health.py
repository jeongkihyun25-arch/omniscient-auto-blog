#!/usr/bin/env python3
"""블로그 건강검진 + 중복글 탐지기 (표준 라이브러리만 사용).

omniscient.kr sitemap.xml에서 글 URL을 모아 각 글 HTML을 검사하고
report.json + dashboard.html 을 만든다.
"""
import argparse
import hashlib
import html as html_mod
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path

DEFAULT_SITEMAP = "https://www.omniscient.kr/sitemap.xml"
SITE_HOST = "www.omniscient.kr"
UA = {"User-Agent": "blog-health-check/1.0 (+https://www.omniscient.kr/)"}
STOPWORDS = {
    "그리고", "하지만", "그래서", "있는", "없는", "하는", "되는", "에서", "으로",
    "에게", "까지", "부터", "대한", "통해", "위해", "경우", "정도", "이번",
    "the", "and", "for", "with", "this", "that", "from", "your", "you",
}
AFFILIATE_HINTS = ("trip.com", "myrealtrip", "마이리얼트립", "트립닷컴")
CACHE_VERSION = 1
LINK_CACHE_TTL_DAYS = 7
DEFAULT_FEED = "https://www.omniscient.kr/feeds/posts/default?alt=json&max-results=25"
# 정상 제휴 기준 (검증용 상수 — 리포트/대시보드에는 값을 저장하지 않음)
_TRIP_EXPECTED = {"Allianceid": "11866842", "SID": "339241477", "trip_sub3": "D22803972"}
_MRT_EXPECTED = {"mylink_id": "11443807", "utm_source": "mktpartner"}
_EXPIRED_PATTERNS = [
    r"(?:2024|2025)년[^.。]{0,25}(?:축제|할인|행사|이벤트|세일)",
    r"(?:축제|할인|행사|이벤트|세일)[^.。]{0,25}(?:마감|종료|끝났)",
    r"(?:신청|접수|예매)\s*(?:마감|종료)",
    r"\d{1,2}월\s*\d{1,2}일까지\s*(?:할인|신청|접수|예매)",
]


# ---------- 수집 ----------
def _retry_after_seconds(headers, default):
    """Retry-After 헤더(초 또는 HTTP 날짜)를 초로 변환. 없으면 default."""
    if not headers:
        return default
    val = headers.get("Retry-After") if hasattr(headers, "get") else None
    if not val:
        return default
    val = str(val).strip()
    if val.isdigit():
        return min(int(val), 120)
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(val)
        if dt is not None:
            if dt.tzinfo is None:
                from datetime import timezone as _tz
                dt = dt.replace(tzinfo=_tz.utc)
            return max(0, min(int((dt - datetime.now(timezone.utc)).total_seconds()), 120))
    except Exception:
        pass
    return default


def fetch_with_retry(url, timeout=20, max_retries=3, sleep=time.sleep, opener=None):
    """429 응답 시 Retry-After를 존중해 지수 백오프로 최대 max_retries회 재시도."""
    opener = opener or urllib.request.urlopen
    attempt = 0
    while True:
        req = urllib.request.Request(url, headers=UA)
        try:
            with opener(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code != 429 or attempt >= max_retries:
                raise
            backoff = 2 ** (attempt + 1)  # 2, 4, 8초
            wait = max(backoff, _retry_after_seconds(e.headers, backoff))
            sleep(wait)
            attempt += 1


def fetch(url, timeout=20):
    return fetch_with_retry(url, timeout=timeout)


def parse_sitemap(xml_text):
    """sitemap.xml(또는 sitemap index)에서 글 URL 목록 추출."""
    urls = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", xml_text)
    for el in root.iter():
        if el.tag.rsplit("}", 1)[-1] == "loc" and el.text:
            urls.append(el.text.strip())
    return urls


def parse_sitemap_entries(xml_text):
    """sitemap에서 (url, lastmod) 목록 추출. lastmod 없으면 빈 문자열."""
    entries = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return [(u, "") for u in parse_sitemap(xml_text)]
    for url_el in root.iter():
        if url_el.tag.rsplit("}", 1)[-1] not in ("url", "sitemap"):
            continue
        loc = lastmod = ""
        for child in url_el:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "loc" and child.text:
                loc = child.text.strip()
            elif tag == "lastmod" and child.text:
                lastmod = child.text.strip()
        if loc:
            entries.append((loc, lastmod))
    return entries or [(u, "") for u in parse_sitemap(xml_text)]


def collect_post_entries(sitemap_url=DEFAULT_SITEMAP, fetcher=fetch, limit=0):
    entries, seen, queue, seen_maps = [], set(), [sitemap_url], set()
    while queue:
        sm = queue.pop(0)
        if sm in seen_maps:
            continue
        seen_maps.add(sm)
        for u, lastmod in parse_sitemap_entries(fetcher(sm)):
            if u.endswith(".xml"):
                queue.append(u)
            elif re.search(r"/\d{4}/\d{2}/.+\.html$", u) or u.rstrip("/") != "https://" + SITE_HOST:
                if u not in seen:
                    seen.add(u)
                    entries.append({"url": u, "lastmod": lastmod})
    return entries[:limit] if limit else entries


def collect_post_urls(sitemap_url=DEFAULT_SITEMAP, fetcher=fetch, limit=0):
    return [e["url"] for e in collect_post_entries(sitemap_url, fetcher, limit)]


# ---------- 링크 상태 ----------
class LinkChecker:
    """링크 상태 확인. 같은 URL은 캐시로 1회만, 최대 5개 병렬 확인.

    제휴 링크는 쿼리를 뺀 주소로 캐시해 글마다 키워드만 다른 링크를
    반복 확인하지 않는다. 429가 끝까지 풀리지 않으면 None(미조회).
    """

    def __init__(self, timeout=5, delay=0.2, max_retries=3, sleep=time.sleep,
                 opener=None, max_workers=5, seed_cache=None):
        # seed_cache: {cache_key: status} — 이전 실행에서 재사용(TTL 내)
        self.cache, self.timeout = dict(seed_cache or {}), timeout
        self.delay, self.max_retries, self.sleep = delay, max_retries, sleep
        self.opener = opener or urllib.request.urlopen
        self.max_workers = max(1, min(max_workers, 5))
        self._lock = threading.Lock()
        self._requested = False

    @staticmethod
    def _cache_key(url):
        p = urllib.parse.urlparse(url)
        host = p.netloc.lower()
        if host.endswith("trip.com") or "myrealtrip" in host:
            return urllib.parse.urlunparse((p.scheme, p.netloc, p.path, "", "", ""))
        return url.split("#")[0]

    def _request_once(self, url, method):
        req = urllib.request.Request(url, headers=UA, method=method)
        with self.opener(req, timeout=self.timeout) as r:
            return r.status

    def _check_uncached(self, url):
        with self._lock:
            wait = self.delay if self._requested else 0
            self._requested = True
        if wait > 0:
            self.sleep(wait)
        status = None
        for method in ("HEAD", "GET"):
            attempt = 0
            while True:
                try:
                    status = self._request_once(url, method)
                    break
                except urllib.error.HTTPError as e:
                    if e.code == 429:
                        if attempt >= self.max_retries:
                            status = None
                            break
                        backoff = 2 ** (attempt + 1)
                        self.sleep(max(backoff, _retry_after_seconds(e.headers, backoff)))
                        attempt += 1
                        continue
                    status = e.code
                    break
                except Exception:
                    status = 0
                    break
            if status is None or method == "GET" or status not in (403, 405, 501):
                break
        return status

    def __call__(self, url):
        key = self._cache_key(url)
        with self._lock:
            if key in self.cache:
                return self.cache[key]
        status = self._check_uncached(url)
        with self._lock:
            self.cache[key] = status
        return status

    def check_many(self, urls):
        """중복 제거 후 최대 5개 병렬 확인. {url: status} 반환."""
        uniq, seen = [], set()
        for u in urls:
            k = self._cache_key(u)
            if k not in seen:
                seen.add(k); uniq.append(u)
        todo = [u for u in uniq if self._cache_key(u) not in self.cache]
        if todo:
            with ThreadPoolExecutor(max_workers=self.max_workers) as ex:
                list(ex.map(self.__call__, todo))
        return {u: self.cache.get(self._cache_key(u)) for u in urls}


def collect_recent_from_feed(feed_url=DEFAULT_FEED, fetcher=fetch, limit=5):
    """공개 피드(JSON)에서 최근 글 URL·발행일만 가져온다 (개별 페이지 요청 없음)."""
    try:
        data = json.loads(fetcher(feed_url))
    except Exception:
        return []
    entries = (data.get("feed") or {}).get("entry") or []
    recent = []
    for en in entries:
        link = next((l.get("href") for l in en.get("link", [])
                     if l.get("rel") == "alternate"), None)
        if not link:
            continue
        recent.append({
            "url": link,
            "published": ((en.get("published") or {}).get("$t") or "")[:10],
            "title": ((en.get("title") or {}).get("$t") or ""),
        })
        if len(recent) >= limit:
            break
    return recent


def _sanitize_link(url):
    """쿼리(제휴 ID 등)를 제거한 링크 — 공개 리포트 안전용."""
    p = urllib.parse.urlparse(url)
    return urllib.parse.urlunparse((p.scheme, p.netloc, p.path, "", "", ""))


def check_affiliate_link(href):
    """제휴 링크 1개 검사. 문제 사유 목록 반환(정상=빈 목록, 제휴 아님=None)."""
    p = urllib.parse.urlparse(href)
    host = p.netloc.lower()
    params = dict(urllib.parse.parse_qsl(p.query, keep_blank_values=True))
    problems = []
    if host == "trip.com" or host.endswith(".trip.com"):
        if host != "kr.trip.com":
            problems.append("트립닷컴 영문/비한국 도메인 링크 (kr.trip.com 아님)")
        if p.path in ("", "/"):
            problems.append("트립닷컴 홈 링크 (주제 직통 아님)")
        if any(params.get(k) != v for k, v in _TRIP_EXPECTED.items()) \
                or "trip_sub1" not in params:
            problems.append("트립닷컴 제휴 파라미터 불일치/누락")
        return problems
    if "myrealtrip" in host:
        if p.path.startswith("/offers"):
            problems.append("마이리얼트립 /offers 오류 경로 (검색 직통 아님)")
        elif not p.path.startswith("/search"):
            problems.append("마이리얼트립 검색 직통 링크 아님")
        if any(params.get(k) != v for k, v in _MRT_EXPECTED.items()) \
                or not params.get("q"):
            problems.append("마이리얼트립 제휴 파라미터 불일치/누락")
        return problems
    return None


# ---------- HTML 분석 ----------
class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts, self.skip = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript"):
            self.skip += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript") and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        if not self.skip and data.strip():
            self.parts.append(data.strip())


def extract_text(html_text):
    p = _Text()
    try:
        p.feed(html_text)
    except Exception:
        pass
    return " ".join(p.parts)


def tokenize(text):
    return [t for t in re.findall(r"[가-힣a-zA-Z0-9]{2,}", text.lower())
            if t not in STOPWORDS]


def _first(pattern, text, flags=re.I | re.S):
    m = re.search(pattern, text, flags)
    return m.group(1).strip() if m else ""


def analyze_html(html_text, url, link_checker=None, check_links=True,
                 check_external=True, known_urls=None):
    issues = []
    title = html_mod.unescape(re.sub(r"<[^>]+>", "", _first(r"<h1[^>]*>(.*?)</h1>", html_text)
                                     or _first(r"<title[^>]*>(.*?)</title>", html_text))).strip()
    desc = html_mod.unescape(_first(
        r'<meta[^>]+name=["\']description["\'][^>]+content=["\']([^"\']*)["\']', html_text)
        or _first(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+name=["\']description["\']', html_text))
    og_image = _first(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']*)["\']', html_text)
    imgs = re.findall(r"<img\b[^>]*>", html_text, re.I)
    alt_missing = sum(1 for tag in imgs
                      if not re.search(r'\balt\s*=\s*["\'][^"\']+["\']', tag, re.I))
    base64_svg = bool(re.search(r"data:image/svg\+xml;base64", html_text, re.I)) or \
        og_image.startswith("data:image/svg")
    adsense = len(re.findall(r"adsbygoogle|ca-pub-\d+", html_text))
    # ins.adsbygoogle 블록 수 우선, 없으면 ca-pub 등장 수
    ins = len(re.findall(r'class=["\'][^"\']*adsbygoogle', html_text, re.I))
    if ins:
        adsense = ins
    hrefs = [html_mod.unescape(h) for h in re.findall(r'<a\b[^>]+href=["\']([^"\']+)["\']', html_text, re.I)]
    affiliate = sum(1 for h in hrefs if any(k in h.lower() for k in AFFILIATE_HINTS))
    host = urllib.parse.urlparse(url).netloc or SITE_HOST
    internal = []
    for h in hrefs:
        absu = urllib.parse.urljoin(url, h)
        p = urllib.parse.urlparse(absu)
        if p.netloc == host and p.scheme in ("http", "https"):
            clean = absu.split("#")[0]
            if clean.rstrip("/") != url.rstrip("/") and clean not in internal:
                internal.append(clean)
    broken, unchecked_links, checked_internal = [], [], []
    if check_links and link_checker:
        for link in internal:
            if known_urls and link.rstrip("/") in known_urls:
                continue  # 사이트맵에 있는 글 = 존재 확인됨, 요청 생략
            checked_internal.append(link)
            st = link_checker(link)
            if st is None:
                unchecked_links.append(link)  # 429 미조회 — 감점 없음
            elif st == 0 or st >= 400:
                broken.append({"url": link, "status": st})
    # --- 돈 새는 제휴/외부 링크 감시 ---
    affiliate_problems, seen_prob = [], set()
    has_kr_trip = has_mrt_search = False
    external = []
    for h in hrefs:
        absu = urllib.parse.urljoin(url, h)
        p = urllib.parse.urlparse(absu)
        if p.scheme not in ("http", "https") or p.netloc == host:
            continue
        if absu not in external:
            external.append(absu)
        probs = check_affiliate_link(absu)
        if probs is None:
            continue
        if not probs:
            if p.netloc.lower() == "kr.trip.com":
                has_kr_trip = True
            if "myrealtrip" in p.netloc.lower():
                has_mrt_search = True
        for reason in probs:
            key = (_sanitize_link(absu), reason)
            if key not in seen_prob:
                seen_prob.add(key)
                affiliate_problems.append({"link": key[0], "reason": reason})
    if check_links and link_checker:
        # 기본: 제휴 링크만 상태 확인, 일반 외부 링크는 패턴 검사만
        targets = external if check_external else [
            l for l in external if check_affiliate_link(l) is not None]
        for link in targets:
            st = link_checker(link)
            if st is not None and (st == 0 or st >= 400):
                kind = "제휴" if check_affiliate_link(link) is not None else "외부"
                key = (_sanitize_link(link), f"깨진 {kind} 링크")
                if key not in seen_prob:
                    seen_prob.add(key)
                    affiliate_problems.append(
                        {"link": key[0], "reason": f"깨진 {kind} 링크 (HTTP {st})"})
    text = extract_text(html_text)
    char_count = len(re.sub(r"\s+", "", text))
    old_years = sorted(set(re.findall(r"\b(2024|2025)년", text)))
    # --- 구연도·만료 ---
    title_old_years = sorted(set(re.findall(r"\b(2024|2025)년", title)))
    expired_expressions = []
    for pat in _EXPIRED_PATTERNS:
        for m in re.findall(pat, text):
            phrase = m if isinstance(m, str) else " ".join(m)
            if phrase and phrase not in expired_expressions:
                expired_expressions.append(phrase[:40])
    if title_old_years:
        expiry_priority = 1
    elif old_years:
        expiry_priority = 2
    elif expired_expressions:
        expiry_priority = 3
    else:
        expiry_priority = None

    score = 100
    if broken:
        score -= min(20, 5 * len(broken)); issues.append(f"깨진 내부링크 {len(broken)}개")
    if imgs and alt_missing:
        score -= round(10 * alt_missing / len(imgs)); issues.append(f"이미지 alt 누락 {alt_missing}/{len(imgs)}개")
    if not desc:
        score -= 10; issues.append("meta description 누락")
    elif not (120 <= len(desc) <= 150):
        score -= 5; issues.append(f"meta description 길이 {len(desc)}자 (기준 120~150자)")
    if adsense < 3:
        score -= (3 - adsense) * 5; issues.append(f"AdSense {adsense}곳 (기준 3곳)")
    if affiliate == 0:
        score -= 10; issues.append("제휴 버튼 없음 (트립닷컴/마이리얼트립)")
    elif affiliate == 1:
        score -= 5; issues.append("제휴 버튼 1개 (중간·하단 2곳 권장)")
    if base64_svg:
        score -= 10; issues.append("base64 SVG 대표이미지 사용")
    if old_years:
        score -= 5; issues.append("구연도 표기: " + ", ".join(y + "년" for y in old_years))
    if len(internal) < 3:
        score -= 5; issues.append(f"내부링크 {len(internal)}개 (기준 3개 이상)")
    if char_count < 1500:
        score -= 5; issues.append(f"본문 짧음 ({char_count}자)")

    body_top = [w for w, _ in Counter(tokenize(text)).most_common(80)]
    link_targets = sorted({_sanitize_link(l) for l in external
                           if check_affiliate_link(l) is not None}
                          | set(checked_internal))
    return {
        "url": url, "title": title or url, "score": max(0, score),
        "cache_version": CACHE_VERSION,
        "content_hash": hashlib.sha256(html_text.encode("utf-8")).hexdigest(),
        "title_tokens": tokenize(title), "body_top_tokens": body_top,
        "link_targets": link_targets,
        "issues": issues, "char_count": char_count,
        "meta_description_length": len(desc),
        "images": len(imgs), "alt_missing": alt_missing,
        "adsense": adsense, "affiliate_links": affiliate,
        "base64_svg": base64_svg, "old_years": old_years,
        "internal_links": len(internal), "broken_internal_links": broken,
        "unchecked_internal_links": unchecked_links, "status": "검사완료",
        "affiliate_problems": affiliate_problems,
        "has_kr_trip_direct": has_kr_trip, "has_myrealtrip_search": has_mrt_search,
        "title_old_years": title_old_years,
        "expired_expressions": expired_expressions[:5],
        "expiry_priority": expiry_priority,
        "_tokens": tokenize(title), "_body_tokens": tokenize(text),
    }


# ---------- 중복 탐지 ----------
def jaccard(a, b):
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def find_duplicates(posts, threshold=0.30):
    pairs = []
    prepared = []
    for p in posts:  # 본문 상위 토큰은 글마다 1회만 계산 (기존: 쌍마다 재계산)
        body = p.get("body_top_tokens") or \
            [w for w, _ in Counter(p.get("_body_tokens", [])).most_common(80)]
        prepared.append((p, p.get("title_tokens") or p.get("_tokens", []), body))
    for i in range(len(prepared)):
        for j in range(i + 1, len(prepared)):
            a, a_tok, body_a = prepared[i]
            b, b_tok, body_b = prepared[j]
            t = jaccard(a_tok, b_tok)
            bd = jaccard(body_a, body_b)
            sim = 0.6 * t + 0.4 * bd
            if sim >= threshold:
                pairs.append({
                    "a_url": a["url"], "a_title": a["title"],
                    "b_url": b["url"], "b_title": b["title"],
                    "similarity": round(sim * 100, 1),
                    "title_similarity": round(t * 100, 1),
                    "body_similarity": round(bd * 100, 1),
                    "shared_keywords": [w for w in body_a if w in set(body_b)][:10],
                })
    return sorted(pairs, key=lambda p: -p["similarity"])


# ---------- 출력 ----------
def unchecked_post(url, reason="429 응답으로 미조회"):
    """조회 실패 글 자리표시자. 점수 없음(None), 평균에서 제외."""
    return {
        "url": url, "title": url, "score": None, "status": "미조회",
        "issues": [f"미조회: {reason}"], "char_count": 0,
        "meta_description_length": 0, "images": 0, "alt_missing": 0,
        "adsense": 0, "affiliate_links": 0, "base64_svg": False,
        "old_years": [], "internal_links": 0, "broken_internal_links": [],
        "unchecked_internal_links": [], "_tokens": [], "_body_tokens": [],
        "affiliate_problems": [], "has_kr_trip_direct": False,
        "has_myrealtrip_search": False, "title_old_years": [],
        "expired_expressions": [], "expiry_priority": None,
    }


def new_post_checklist(post):
    """새 글 체크리스트 — 빠진 항목만 1줄 요약."""
    missing = []
    if not post.get("has_kr_trip_direct"):
        missing.append("트립닷컴 kr 직통")
    if not post.get("has_myrealtrip_search"):
        missing.append("마이리얼트립 검색 직통")
    if post.get("adsense", 0) < 3:
        missing.append(f"AdSense {post.get('adsense', 0)}/3곳")
    if post.get("internal_links", 0) < 3:
        missing.append(f"내부링크 {post.get('internal_links', 0)}/3개")
    if post.get("alt_missing"):
        missing.append(f"사진 alt {post['alt_missing']}개 누락")
    if not (120 <= post.get("meta_description_length", 0) <= 150):
        missing.append(f"검색설명 {post.get('meta_description_length', 0)}자")
    return {
        "url": post["url"], "title": post["title"],
        "published": post.get("published", ""),
        "missing": missing,
        "summary": "빠진 항목: " + ", ".join(missing) if missing else "체크리스트 통과",
    }


def build_report(posts, duplicates, recent=None, recent_count=5,
                 newly_checked=None, reused=None, link_cache=None):
    ordered = sorted(posts, key=lambda x: (x["score"] is None, x["score"] or 0))
    clean = [{k: v for k, v in p.items() if not k.startswith("_")} for p in ordered]
    scored = [p["score"] for p in clean if p["score"] is not None]
    avg = round(sum(scored) / len(scored), 1) if scored else 0
    affiliate_problems = [
        {"post_url": p["url"], "post_title": p["title"], **prob}
        for p in clean for prob in p.get("affiliate_problems", [])]
    expiry_posts = sorted(
        ({"url": p["url"], "title": p["title"], "priority": p["expiry_priority"],
          "title_old_years": p.get("title_old_years", []),
          "old_years": p.get("old_years", []),
          "expired_expressions": p.get("expired_expressions", [])}
         for p in clean if p.get("expiry_priority")),
        key=lambda x: x["priority"])
    by_url = {p["url"].rstrip("/"): p for p in clean}
    if recent:
        checklist_posts = []
        for r in recent[:recent_count]:
            p = by_url.get(r["url"].rstrip("/"))
            if p:
                checklist_posts.append({**p, "published": r.get("published", "")})
    else:  # 피드 실패 시 사이트맵 앞부분(최신순 가정) 사용
        checklist_posts = clean[:recent_count]
    checklist = [new_post_checklist(p) for p in checklist_posts
                 if p.get("score") is not None]
    return {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "site": "https://" + SITE_HOST,
        "summary": {
            "posts": len(clean), "average_score": avg,
            "unchecked_posts": sum(1 for p in clean if p["score"] is None),
            "posts_with_issues": sum(1 for p in clean if p["issues"]),
            "broken_links": sum(len(p["broken_internal_links"]) for p in clean),
            "duplicate_pairs": len(duplicates),
            "affiliate_problems": len(affiliate_problems),
            "expiry_posts": len(expiry_posts),
            "newly_checked_posts": newly_checked if newly_checked is not None else len(clean),
            "reused_posts": reused or 0,
        },
        "link_cache": link_cache or {},
        "posts": clean, "duplicates": duplicates,
        "affiliate_problems": affiliate_problems,
        "expiry_posts": expiry_posts,
        "new_post_checklist": checklist,
    }


def render_dashboard(report):
    e = html_mod.escape
    s = report["summary"]
    rows = []
    for p in report["posts"]:
        color = "#999" if p["score"] is None else "#c0392b" if p["score"] < 60 else "#e67e22" if p["score"] < 85 else "#27ae60"
        score_label = "미조회" if p["score"] is None else p["score"]
        issues = "<br>".join("· " + e(i) for i in p["issues"]) or "문제 없음"
        rows.append(
            f'<tr><td class="score" style="color:{color}">{score_label}</td>'
            f'<td><a href="{e(p["url"])}">{e(p["title"])}</a>'
            f'<div class="meta">글자수 {p["char_count"]} · 설명 {p["meta_description_length"]}자 · '
            f'이미지 {p["images"]}(alt누락 {p["alt_missing"]}) · AdSense {p["adsense"]} · '
            f'제휴 {p["affiliate_links"]} · 내부링크 {p["internal_links"]}</div>'
            f'<div class="issues">{issues}</div></td></tr>')
    dups = []
    for d in report["duplicates"]:
        dups.append(
            f'<li><b>{d["similarity"]}%</b> '
            f'<a href="{e(d["a_url"])}">{e(d["a_title"])}</a> ↔ '
            f'<a href="{e(d["b_url"])}">{e(d["b_title"])}</a>'
            f'<div class="meta">제목 {d["title_similarity"]}% · 본문 {d["body_similarity"]}% · '
            f'공통 키워드: {e(", ".join(d["shared_keywords"]))}</div></li>')
    aff = [f'<li><a href="{e(a["post_url"])}">{e(a["post_title"])}</a>'
           f'<div class="issues">{e(a["reason"])}</div>'
           f'<div class="meta">{e(a["link"])}</div></li>'
           for a in report.get("affiliate_problems", [])]
    exp = []
    for x in report.get("expiry_posts", []):
        label = {1: "제목 구연도", 2: "본문 구연도", 3: "만료 표현"}[x["priority"]]
        detail = ", ".join(y + "년" for y in x["old_years"]) or \
            ", ".join(x["expired_expressions"])
        exp.append(f'<li><b>[{label}]</b> <a href="{e(x["url"])}">{e(x["title"])}</a>'
                   f'<div class="meta">{e(detail)}</div></li>')
    chk = [f'<li><a href="{e(c["url"])}">{e(c["title"])}</a>'
           f'<div class="{"meta" if not c["missing"] else "issues"}">'
           f'{e(c["published"] + " · " if c["published"] else "")}{e(c["summary"])}</div></li>'
           for c in report.get("new_post_checklist", [])]
    return f"""<!DOCTYPE html>
<html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>블로그 건강검진 대시보드</title>
<style>
body{{font-family:-apple-system,'Malgun Gothic',sans-serif;margin:0;padding:16px;background:#f7f7f8;color:#222}}
h1{{font-size:20px}} h2{{font-size:16px;margin-top:28px}}
.cards{{display:flex;flex-wrap:wrap;gap:8px}}
.card{{background:#fff;border-radius:10px;padding:12px 16px;box-shadow:0 1px 3px rgba(0,0,0,.08)}}
.card b{{font-size:22px;display:block}} .card span{{font-size:12px;color:#777}}
table{{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden}}
td{{padding:10px;border-bottom:1px solid #eee;vertical-align:top;font-size:14px}}
.score{{font-size:20px;font-weight:700;text-align:center;width:52px}}
a{{color:#1a5fb4;text-decoration:none;word-break:break-all}}
.meta{{font-size:12px;color:#888;margin-top:4px}} .issues{{font-size:13px;color:#b03a2e;margin-top:4px}}
ul{{background:#fff;border-radius:10px;padding:12px 12px 12px 32px}} li{{margin:8px 0;font-size:14px}}
.updated{{font-size:12px;color:#999}}
</style></head><body>
<h1>🩺 블로그 건강검진 대시보드</h1>
<p class="updated">생성: {e(report["generated_at"])} · {e(report["site"])}</p>
<div class="cards">
<div class="card"><b>{s["posts"]}</b><span>검사한 글</span></div>
<div class="card"><b>{s["average_score"]}</b><span>평균 점수</span></div>
<div class="card"><b>{s["posts_with_issues"]}</b><span>문제 있는 글</span></div>
<div class="card"><b>{s["broken_links"]}</b><span>깨진 내부링크</span></div>
<div class="card"><b>{s["duplicate_pairs"]}</b><span>중복 의심 쌍</span></div>
<div class="card"><b>{s.get("unchecked_posts", 0)}</b><span>미조회 글</span></div>
<div class="card"><b>{s.get("affiliate_problems", 0)}</b><span>제휴 링크 문제</span></div>
<div class="card"><b>{s.get("expiry_posts", 0)}</b><span>구연도·만료 글</span></div>
<div class="card"><b>{s.get("newly_checked_posts", s["posts"])}</b><span>이번에 새로 검사</span></div>
<div class="card"><b>{s.get("reused_posts", 0)}</b><span>캐시 재사용</span></div>
</div>
<h2>새 글 체크리스트 (최근 글)</h2>
<ul>{''.join(chk) or '<li>최근 글 없음</li>'}</ul>
<h2>돈 새는 제휴 링크</h2>
<ul>{''.join(aff) or '<li>제휴 링크 문제 없음</li>'}</ul>
<h2>구연도·만료 글 (우선순위순)</h2>
<ul>{''.join(exp) or '<li>구연도·만료 글 없음</li>'}</ul>
<h2>글별 점수 (낮은 순 — 먼저 고칠 글)</h2>
<table>{''.join(rows) or '<tr><td>글 없음</td></tr>'}</table>
<h2>중복 의심 글 쌍</h2>
<ul>{''.join(dups) or '<li>중복 의심 쌍 없음</li>'}</ul>
</body></html>
"""


def write_outputs(report, out_dir):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "dashboard.html").write_text(render_dashboard(report), encoding="utf-8")


def collect_link_targets(pages, known_urls, check_external=False):
    """검사할 링크만 모은다: 사이트맵에 없는 내부 링크 + 제휴 링크
    (+옵션 시 일반 외부 링크). 중복은 LinkChecker 캐시가 제거."""
    targets = []
    for url, page in pages:
        if page is None:
            continue
        host = urllib.parse.urlparse(url).netloc or SITE_HOST
        for h in re.findall(r'<a\b[^>]+href=["\']([^"\']+)["\']', page, re.I):
            absu = urllib.parse.urljoin(url, html_mod.unescape(h)).split("#")[0]
            pp = urllib.parse.urlparse(absu)
            if pp.scheme not in ("http", "https"):
                continue
            if pp.netloc == host:
                if absu.rstrip("/") not in known_urls and absu.rstrip("/") != url.rstrip("/"):
                    targets.append(absu)
            elif check_external or check_affiliate_link(absu) is not None:
                targets.append(absu)
    return targets


def _elapsed(start):
    sec = int(time.monotonic() - start)
    return f"{sec // 60:02d}:{sec % 60:02d}"



# ---------- 증분 캐시 ----------
def load_previous_report(out_dir):
    """이전 report.json 로드. 없거나 깨졌으면 None (전체 검사)."""
    try:
        data = json.loads((Path(out_dir) / "report.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) and data.get("posts") else None
    except Exception:
        return None


def reusable_post(prev_post, lastmod):
    """이전 결과를 재사용해도 되는지. lastmod 동일 + 캐시 필드 완비 + 검사완료만."""
    return bool(prev_post and lastmod
                and prev_post.get("lastmod") == lastmod
                and prev_post.get("cache_version") == CACHE_VERSION
                and prev_post.get("score") is not None
                and prev_post.get("body_top_tokens") is not None
                and prev_post.get("link_targets") is not None)


def _parse_dt(value):
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def fresh_link_cache(prev_report, ttl_days=LINK_CACHE_TTL_DAYS, now=None):
    """TTL 내 링크 상태만 {key: status}로 반환. 만료분은 재확인 대상."""
    now = now or datetime.now(timezone.utc)
    fresh = {}
    for key, entry in ((prev_report or {}).get("link_cache") or {}).items():
        if not isinstance(entry, dict):
            continue
        checked = _parse_dt(entry.get("checked_at"))
        if checked and now - checked <= timedelta(days=ttl_days):
            fresh[key] = entry.get("status")
    return fresh


def export_link_cache(checker, prev_report=None, ttl_days=LINK_CACHE_TTL_DAYS, now=None):
    """이번 실행 링크 캐시 + TTL 내 이전 캐시를 checked_at과 함께 저장."""
    now = now or datetime.now(timezone.utc)
    out = {}
    for key, entry in ((prev_report or {}).get("link_cache") or {}).items():
        if isinstance(entry, dict):
            checked = _parse_dt(entry.get("checked_at"))
            if checked and now - checked <= timedelta(days=ttl_days):
                out[key] = entry
    for key, status in checker.cache.items():
        if key not in out:  # 이번에 새로 확인한 것만 시각 갱신
            out[key] = {"status": status, "checked_at": now.isoformat(timespec="seconds")}
    return out


def patch_reused_link_status(post, checker):
    """재사용 글의 링크가 재확인됐으면 깨진 링크·점수를 갱신."""
    targets = post.get("link_targets") or []
    if not targets:
        return post
    host = urllib.parse.urlparse(post["url"]).netloc or SITE_HOST
    old_broken = post.get("broken_internal_links") or []
    new_broken, unchecked = [], []
    affiliate_broken = []
    for link in targets:
        st = checker.cache.get(LinkChecker._cache_key(link))
        if urllib.parse.urlparse(link).netloc == host:
            if st is None:
                unchecked.append(link)
            elif st == 0 or st >= 400:
                new_broken.append({"url": link, "status": st})
        elif st is not None and (st == 0 or st >= 400):
            affiliate_broken.append(
                {"link": link, "reason": f"깨진 제휴 링크 (HTTP {st})"})
    if new_broken == old_broken and not affiliate_broken:
        return post
    post = dict(post)
    old_penalty = min(20, 5 * len(old_broken))
    new_penalty = min(20, 5 * len(new_broken))
    if post.get("score") is not None:
        post["score"] = max(0, min(100, post["score"] + old_penalty - new_penalty))
    issues = [i for i in post.get("issues", []) if not i.startswith("깨진 내부링크")]
    if new_broken:
        issues.insert(0, f"깨진 내부링크 {len(new_broken)}개")
    post["issues"] = issues
    post["broken_internal_links"] = new_broken
    post["unchecked_internal_links"] = unchecked
    probs = [x for x in post.get("affiliate_problems", [])
             if not x["reason"].startswith("깨진 제휴 링크")]
    post["affiliate_problems"] = probs + affiliate_broken
    return post


def restore_cached_post(prev_post):
    """이전 글 결과를 중복 탐지용 토큰까지 복원해 반환."""
    post = dict(prev_post)
    post["_tokens"] = post.get("title_tokens") or tokenize(post.get("title", ""))
    post["_body_tokens"] = post.get("body_top_tokens") or []
    return post


def main(argv=None):
    ap = argparse.ArgumentParser(description="블로그 건강검진 + 중복글 탐지기")
    ap.add_argument("--sitemap", default=DEFAULT_SITEMAP)
    ap.add_argument("--out", default=".")
    ap.add_argument("--limit", type=int, default=0, help="검사 글 수 제한(0=전체)")
    ap.add_argument("--no-link-check", action="store_true", help="깨진 링크 검사 생략")
    ap.add_argument("--threshold", type=float, default=0.30, help="중복 유사도 기준(0~1)")
    ap.add_argument("--delay", type=float, default=0.7,
                    help="글 요청 사이 딜레이 초 (429 방지, 기본 0.7)")
    ap.add_argument("--link-delay", type=float, default=0.2,
                    help="링크 상태 확인 요청 사이 딜레이 초 (기본 0.2)")
    ap.add_argument("--feed", default=DEFAULT_FEED,
                    help="최근 글 확인용 공개 피드 JSON (빈 값이면 사용 안 함)")
    ap.add_argument("--recent", type=int, default=5, help="새 글 체크리스트 글 수")
    ap.add_argument("--full", action="store_true",
                    help="캐시 무시하고 전체 글 다시 검사")
    ap.add_argument("--link-cache-ttl-days", type=int, default=LINK_CACHE_TTL_DAYS,
                    help="링크 상태 캐시 재사용 기간(일, 기본 7)")
    ap.add_argument("--check-external-links", action="store_true",
                    help="일반 외부 링크도 상태 확인 (기본: 제휴·내부만, 나머지는 패턴 검사만)")
    args = ap.parse_args(argv)

    start = time.monotonic()
    entries = collect_post_entries(args.sitemap, limit=args.limit)
    urls = [e["url"] for e in entries]
    known_urls = {u.rstrip("/") for u in urls}
    prev = None if args.full else load_previous_report(args.out)
    prev_by_url = {p["url"].rstrip("/"): p for p in (prev or {}).get("posts", [])}
    checker = LinkChecker(delay=args.link_delay,
                          seed_cache=fresh_link_cache(prev, args.link_cache_ttl_days))
    to_fetch, reused_posts = [], []
    for e in entries:
        prev_post = prev_by_url.get(e["url"].rstrip("/"))
        if reusable_post(prev_post, e["lastmod"]):
            reused_posts.append(restore_cached_post(prev_post))
        else:
            to_fetch.append(e)
    print(f"[증분] 전체 {len(entries)}편 · 새로 검사 {len(to_fetch)}편 · "
          f"캐시 재사용 {len(reused_posts)}편", flush=True)
    pages, unchecked = [], {}
    for i, e in enumerate(to_fetch, 1):
        url = e["url"]
        if i > 1 and args.delay > 0:
            time.sleep(args.delay)
        try:
            pages.append((url, fetch(url)))
        except urllib.error.HTTPError as ex:
            reason = "429 응답 (재시도 후에도 제한)" if ex.code == 429 else f"HTTP {ex.code}"
            unchecked[url] = reason; pages.append((url, None))
        except Exception as ex:
            unchecked[url] = str(ex)[:80]; pages.append((url, None))
        if i % 25 == 0 or i == len(to_fetch):
            print(f"[수집 {i}/{len(to_fetch)} · 경과 {_elapsed(start)}]", flush=True)
    if not args.no_link_check:
        targets = collect_link_targets(pages, known_urls, args.check_external_links)
        # 재사용 글 중 링크 캐시가 만료된 것만 재확인
        for post in reused_posts:
            for link in post.get("link_targets") or []:
                if LinkChecker._cache_key(link) not in checker.cache:
                    targets.append(link)
        print(f"[링크 확인 {len(set(targets))}개 · 경과 {_elapsed(start)}]", flush=True)
        checker.check_many(targets)
    lastmod_by_url = {e["url"]: e["lastmod"] for e in entries}
    posts = [patch_reused_link_status(p, checker) if not args.no_link_check else p
             for p in reused_posts]
    for i, (url, page) in enumerate(pages, 1):
        if page is None:
            print(f"[{i}/{len(to_fetch)} · {_elapsed(start)}] 미조회 {url}: {unchecked[url]}",
                  file=sys.stderr)
            post = unchecked_post(url, unchecked[url])
        else:
            post = analyze_html(page, url, checker,
                                check_links=not args.no_link_check,
                                check_external=args.check_external_links,
                                known_urls=known_urls)
        post["lastmod"] = lastmod_by_url.get(url, "")
        posts.append(post)
        if i % 25 == 0 or i == len(pages):
            print(f"[분석 {i}/{len(pages)} · 경과 {_elapsed(start)}]", flush=True)
    recent = collect_recent_from_feed(args.feed, limit=args.recent) if args.feed else []
    report = build_report(posts, find_duplicates(posts, args.threshold),
                          recent=recent, recent_count=args.recent,
                          newly_checked=len(to_fetch), reused=len(reused_posts),
                          link_cache=export_link_cache(
                              checker, prev, args.link_cache_ttl_days))
    write_outputs(report, args.out)
    print(json.dumps(report["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
