#!/usr/bin/env python3
"""블로그 건강검진 + 중복글 탐지기 (표준 라이브러리만 사용).

omniscient.kr sitemap.xml에서 글 URL을 모아 각 글 HTML을 검사하고
report.json + dashboard.html 을 만든다.
"""
import argparse
import html as html_mod
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timezone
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


def collect_post_urls(sitemap_url=DEFAULT_SITEMAP, fetcher=fetch, limit=0):
    urls, queue, seen_maps = [], [sitemap_url], set()
    while queue:
        sm = queue.pop(0)
        if sm in seen_maps:
            continue
        seen_maps.add(sm)
        for u in parse_sitemap(fetcher(sm)):
            if u.endswith(".xml"):
                queue.append(u)
            elif re.search(r"/\d{4}/\d{2}/.+\.html$", u) or u.rstrip("/") != "https://" + SITE_HOST:
                if u not in urls:
                    urls.append(u)
    return urls[:limit] if limit else urls


# ---------- 링크 상태 ----------
class LinkChecker:
    """링크 상태 확인. 요청 사이 딜레이 + 429 시 백오프 재시도.

    429가 끝까지 풀리지 않으면 None(미조회)을 반환해 깨진 링크로 오판하지 않는다.
    """

    def __init__(self, timeout=10, delay=0.2, max_retries=3, sleep=time.sleep, opener=None):
        self.cache, self.timeout = {}, timeout
        self.delay, self.max_retries, self.sleep = delay, max_retries, sleep
        self.opener = opener or urllib.request.urlopen
        self._requested = False

    def _request_once(self, url, method):
        req = urllib.request.Request(url, headers=UA, method=method)
        with self.opener(req, timeout=self.timeout) as r:
            return r.status

    def __call__(self, url):
        if url in self.cache:
            return self.cache[url]
        if self._requested and self.delay > 0:
            self.sleep(self.delay)
        self._requested = True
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
                            status = None  # 미조회 (깨진 링크 아님)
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
        self.cache[url] = status
        return status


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


def analyze_html(html_text, url, link_checker=None, check_links=True):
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
    broken, unchecked_links = [], []
    if check_links and link_checker:
        for link in internal:
            st = link_checker(link)
            if st is None:
                unchecked_links.append(link)  # 429 미조회 — 감점 없음
            elif st == 0 or st >= 400:
                broken.append({"url": link, "status": st})
    text = extract_text(html_text)
    char_count = len(re.sub(r"\s+", "", text))
    old_years = sorted(set(re.findall(r"\b(2024|2025)년", text)))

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

    return {
        "url": url, "title": title or url, "score": max(0, score),
        "issues": issues, "char_count": char_count,
        "meta_description_length": len(desc),
        "images": len(imgs), "alt_missing": alt_missing,
        "adsense": adsense, "affiliate_links": affiliate,
        "base64_svg": base64_svg, "old_years": old_years,
        "internal_links": len(internal), "broken_internal_links": broken,
        "unchecked_internal_links": unchecked_links, "status": "검사완료",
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
    for i in range(len(posts)):
        for j in range(i + 1, len(posts)):
            a, b = posts[i], posts[j]
            t = jaccard(a["_tokens"], b["_tokens"])
            body_a = [w for w, _ in Counter(a["_body_tokens"]).most_common(80)]
            body_b = [w for w, _ in Counter(b["_body_tokens"]).most_common(80)]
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
    }


def build_report(posts, duplicates):
    ordered = sorted(posts, key=lambda x: (x["score"] is None, x["score"] or 0))
    clean = [{k: v for k, v in p.items() if not k.startswith("_")} for p in ordered]
    scored = [p["score"] for p in clean if p["score"] is not None]
    avg = round(sum(scored) / len(scored), 1) if scored else 0
    return {
        "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
        "site": "https://" + SITE_HOST,
        "summary": {
            "posts": len(clean), "average_score": avg,
            "unchecked_posts": sum(1 for p in clean if p["score"] is None),
            "posts_with_issues": sum(1 for p in clean if p["issues"]),
            "broken_links": sum(len(p["broken_internal_links"]) for p in clean),
            "duplicate_pairs": len(duplicates),
        },
        "posts": clean, "duplicates": duplicates,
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
</div>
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
    args = ap.parse_args(argv)

    urls = collect_post_urls(args.sitemap, limit=args.limit)
    checker = LinkChecker(delay=args.link_delay)
    posts = []
    for i, url in enumerate(urls, 1):
        if i > 1 and args.delay > 0:
            time.sleep(args.delay)
        try:
            page = fetch(url)
        except urllib.error.HTTPError as ex:
            reason = "429 응답 (재시도 후에도 제한)" if ex.code == 429 else f"HTTP {ex.code}"
            print(f"[{i}/{len(urls)}] 미조회 {url}: {reason}", file=sys.stderr)
            posts.append(unchecked_post(url, reason))
            continue
        except Exception as ex:
            print(f"[{i}/{len(urls)}] 미조회 {url}: {ex}", file=sys.stderr)
            posts.append(unchecked_post(url, str(ex)[:80]))
            continue
        posts.append(analyze_html(page, url, checker, check_links=not args.no_link_check))
        print(f"[{i}/{len(urls)}] {posts[-1]['score']}점 {url}")
    report = build_report(posts, find_duplicates(posts, args.threshold))
    write_outputs(report, args.out)
    print(json.dumps(report["summary"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
