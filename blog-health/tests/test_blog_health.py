#!/usr/bin/env python3
"""샘플 픽스처 로컬 테스트 (실제 사이트 접속 없음). 실행: python3 tests/test_blog_health.py"""
import json
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import blog_health as bh

FIX = Path(__file__).resolve().parent / "fixtures"
BASE = "https://www.omniscient.kr/2026/09/"


def fake_checker(url):
    return 404 if "gone" in url else 200


def load(name, slug):
    return bh.analyze_html((FIX / name).read_text(encoding="utf-8"),
                           BASE + slug, fake_checker)


class TestBlogHealth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.good = load("good.html", "osaka-hotel.html")
        cls.bad = load("bad.html", "osaka-hotel-2.html")
        cls.other = load("other.html", "jeju-rentcar.html")

    def test_good_post_high_score(self):
        self.assertGreaterEqual(self.good["score"], 95, self.good["issues"])
        self.assertEqual(self.good["adsense"], 3)
        self.assertEqual(self.good["affiliate_links"], 2)
        self.assertEqual(self.good["alt_missing"], 0)
        self.assertEqual(self.good["broken_internal_links"], [])

    def test_bad_post_detects_issues(self):
        joined = " ".join(self.bad["issues"])
        for kw in ("깨진 내부링크", "alt 누락", "description 누락",
                   "AdSense", "제휴 버튼 없음", "base64 SVG", "구연도"):
            self.assertIn(kw, joined)
        self.assertLess(self.bad["score"], 60)
        self.assertEqual(self.bad["broken_internal_links"][0]["status"], 404)

    def test_duplicate_detection(self):
        pairs = bh.find_duplicates([self.good, self.bad, self.other])
        self.assertEqual(len(pairs), 1, pairs)
        self.assertGreater(pairs[0]["similarity"], 30)
        self.assertIn("오사카", pairs[0]["shared_keywords"])

    def test_sitemap_parse(self):
        xml = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <url><loc>https://www.omniscient.kr/2026/09/a.html</loc></url>
        <url><loc>https://www.omniscient.kr/2026/09/b.html</loc></url></urlset>"""
        self.assertEqual(len(bh.parse_sitemap(xml)), 2)

    def test_outputs(self):
        posts = [self.good, self.bad, self.other]
        report = bh.build_report(posts, bh.find_duplicates(posts))
        with tempfile.TemporaryDirectory() as td:
            bh.write_outputs(report, td)
            data = json.loads((Path(td) / "report.json").read_text(encoding="utf-8"))
            dash = (Path(td) / "dashboard.html").read_text(encoding="utf-8")
        self.assertEqual(data["summary"]["posts"], 3)
        self.assertEqual(data["posts"][0]["score"], min(p["score"] for p in posts))
        self.assertIn("건강검진", dash)
        self.assertIn("중복 의심", dash)


class _Resp:
    def __init__(self, body=b"<html>ok</html>", status=200):
        self._body, self.status = body, status
    def read(self):
        return self._body
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False


def _http429(retry_after=None):
    headers = {"Retry-After": str(retry_after)} if retry_after else {}
    return urllib.error.HTTPError("https://x", 429, "Too Many", headers, None)


class TestRateLimit(unittest.TestCase):
    def test_fetch_retries_on_429_with_retry_after(self):
        calls, sleeps = [], []
        def opener(req, timeout=None):
            calls.append(1)
            if len(calls) < 3:
                raise _http429(retry_after=5)
            return _Resp()
        out = bh.fetch_with_retry("https://x", sleep=sleeps.append, opener=opener)
        self.assertIn("ok", out)
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [5, 5])  # Retry-After 존중 (백오프 2,4보다 큼)

    def test_fetch_gives_up_after_3_retries(self):
        calls, sleeps = [], []
        def opener(req, timeout=None):
            calls.append(1)
            raise _http429()
        with self.assertRaises(urllib.error.HTTPError):
            bh.fetch_with_retry("https://x", sleep=sleeps.append, opener=opener)
        self.assertEqual(len(calls), 4)  # 최초 + 재시도 3회
        self.assertEqual(sleeps, [2, 4, 8])  # 지수 백오프

    def test_link_checker_delay_and_429_unchecked(self):
        sleeps = []
        def opener(req, timeout=None):
            raise _http429()
        checker = bh.LinkChecker(delay=0.2, sleep=sleeps.append, opener=opener)
        self.assertIsNone(checker("https://www.omniscient.kr/a.html"))  # 미조회, 깨진 링크 아님
        self.assertEqual(sleeps, [2, 4, 8])
        sleeps.clear()
        checker2 = bh.LinkChecker(delay=0.2, sleep=sleeps.append,
                                  opener=lambda req, timeout=None: _Resp(status=200))
        checker2("https://www.omniscient.kr/a.html")
        checker2("https://www.omniscient.kr/b.html")
        self.assertEqual(sleeps, [0.2])  # 두 번째 요청 전에만 딜레이

    def test_unchecked_post_in_report(self):
        good = load("good.html", "osaka-hotel.html")
        un = bh.unchecked_post(BASE + "x.html")
        report = bh.build_report([un, good], [])
        self.assertEqual(report["summary"]["unchecked_posts"], 1)
        self.assertEqual(report["summary"]["average_score"], good["score"])
        self.assertIsNone(report["posts"][-1]["score"])  # 미조회는 맨 뒤
        self.assertIn("미조회", bh.render_dashboard(report))

    def test_no_sensitive_fields_in_report(self):
        good = load("good.html", "osaka-hotel.html")
        blob = json.dumps(bh.build_report([good], []), ensure_ascii=False).lower()
        for kw in ("ca-pub-", "allianceid", "mylink_id", "sid=", "계좌", "수익"):
            self.assertNotIn(kw, blob)

GOOD_TRIP = ("https://kr.trip.com/hotels/osaka?Allianceid=11866842"
             "&SID=339241477&trip_sub1=&trip_sub3=D22803972")
GOOD_MRT = ("https://www.myrealtrip.com/search?q=osaka"
            "&mylink_id=11443807&utm_source=mktpartner")


class TestAffiliateWatch(unittest.TestCase):
    def test_good_links_pass(self):
        self.assertEqual(bh.check_affiliate_link(GOOD_TRIP), [])
        self.assertEqual(bh.check_affiliate_link(GOOD_MRT), [])
        self.assertIsNone(bh.check_affiliate_link("https://example.com/x"))

    def test_bad_links_flagged(self):
        cases = [
            ("https://www.trip.com/", "영문"),
            ("https://kr.trip.com/", "홈 링크"),
            ("https://kr.trip.com/hotels/osaka", "파라미터"),
            ("https://www.myrealtrip.com/offers?keyword=osaka", "/offers"),
            ("https://www.myrealtrip.com/search?q=osaka", "파라미터"),
        ]
        for url, kw in cases:
            self.assertTrue(any(kw in r for r in bh.check_affiliate_link(url)), url)

    def test_problems_in_report_without_ids(self):
        html = f"""<html><head><title>2025년 오사카 축제</title></head><body>
        <h1>2025년 오사카 축제</h1><p>2025년 축제 할인 신청 마감 안내입니다.</p>
        <a href="https://www.trip.com/">트립</a>
        <a href="{GOOD_MRT}">마이리얼</a>
        <a href="https://partner.example.com/gone">깨진 제휴</a>
        </body></html>"""
        post = bh.analyze_html(html, BASE + "fest.html",
                               lambda u: 404 if "gone" in u else 200)
        reasons = " ".join(p["reason"] for p in post["affiliate_problems"])
        self.assertIn("영문", reasons)
        self.assertIn("깨진 외부 링크", reasons)
        self.assertTrue(post["has_myrealtrip_search"])
        self.assertFalse(post["has_kr_trip_direct"])
        report = bh.build_report([post], [])
        blob = json.dumps(report, ensure_ascii=False).lower()
        for kw in ("allianceid", "mylink_id", "sid=", "11866842", "11443807"):
            self.assertNotIn(kw, blob)
        self.assertGreaterEqual(report["summary"]["affiliate_problems"], 2)
        self.assertIn("돈 새는 제휴 링크", bh.render_dashboard(report))


class TestExpiryAndChecklist(unittest.TestCase):
    def test_expiry_priority_order(self):
        def mk(title, body, slug):
            return bh.analyze_html(
                f"<html><body><h1>{title}</h1><p>{body}</p></body></html>",
                BASE + slug, fake_checker)
        p1 = mk("2024년 가이드", "본문", "a.html")
        p2 = mk("가이드", "2025년 기준 정보입니다", "b.html")
        p3 = mk("가이드2", "축제 할인 신청 마감", "c.html")
        report = bh.build_report([p3, p2, p1], [])
        self.assertEqual([x["priority"] for x in report["expiry_posts"]], [1, 2, 3])

    def test_new_post_checklist(self):
        desc = "가" * 130
        html = f"""<html><head><meta name="description" content="{desc}"></head><body>
        <h1>새 글</h1><p>{'본문 내용입니다. ' * 200}</p>
        <ins class="adsbygoogle"></ins><ins class="adsbygoogle"></ins>
        <ins class="adsbygoogle"></ins>
        <a href="{GOOD_TRIP}">트립</a><a href="{GOOD_MRT}">마이리얼</a>
        <a href="{BASE}a.html">내부1</a><a href="{BASE}b.html">내부2</a>
        <a href="{BASE}c.html">내부3</a>
        <img src="x.jpg" alt="사진"></body></html>"""
        post = bh.analyze_html(html, BASE + "new.html", fake_checker)
        chk = bh.new_post_checklist(post)
        self.assertEqual(chk["missing"], [], chk)
        bad = bh.new_post_checklist(load("bad.html", "osaka-hotel-2.html"))
        self.assertIn("트립닷컴", bad["summary"])
        self.assertIn("AdSense", bad["summary"])

    def test_recent_from_feed(self):
        feed = json.dumps({"feed": {"entry": [
            {"title": {"$t": "새 글"}, "published": {"$t": "2026-12-29T10:00:00+09:00"},
             "link": [{"rel": "alternate", "href": BASE + "new.html"}]},
            {"title": {"$t": "옛 글"}, "published": {"$t": "2026-12-20T10:00:00+09:00"},
             "link": [{"rel": "alternate", "href": BASE + "old.html"}]},
        ]}})
        recent = bh.collect_recent_from_feed("https://x/feed", fetcher=lambda u: feed, limit=1)
        self.assertEqual(len(recent), 1)
        self.assertEqual(recent[0]["published"], "2026-12-29")
        self.assertEqual(bh.collect_recent_from_feed(
            "https://x", fetcher=lambda u: (_ for _ in ()).throw(OSError())), [])


class TestSpeed(unittest.TestCase):
    def test_cache_and_affiliate_query_dedup(self):
        calls = []
        def opener(req, timeout=None):
            calls.append(req.full_url)
            return _Resp(status=200)
        c = bh.LinkChecker(delay=0, sleep=lambda x: None, opener=opener)
        self.assertEqual(c.timeout, 5)
        c("https://kr.trip.com/hotels/osaka?q=1")
        c("https://kr.trip.com/hotels/osaka?q=2")  # 쿼리만 다름 -> 캐시
        c("https://kr.trip.com/hotels/osaka?q=1")
        self.assertEqual(len(calls), 1)

    def test_check_many_dedups(self):
        calls = []
        def opener(req, timeout=None):
            calls.append(req.full_url)
            return _Resp(status=200)
        c = bh.LinkChecker(delay=0, sleep=lambda x: None, opener=opener)
        urls = [f"https://example.com/{i % 3}" for i in range(30)]
        out = c.check_many(urls)
        self.assertEqual(len(calls), 3)  # 같은 URL 1회만
        self.assertTrue(all(v == 200 for v in out.values()))
        self.assertLessEqual(c.max_workers, 5)

    def test_collect_targets_scope(self):
        page = f"""<html><body>
        <a href="{BASE}known.html">아는 내부</a>
        <a href="{BASE}unknown.html">모르는 내부</a>
        <a href="{GOOD_TRIP}">제휴</a>
        <a href="https://example.com/ext">일반 외부</a></body></html>"""
        known = {(BASE + "known.html").rstrip("/"), (BASE + "post.html").rstrip("/")}
        targets = bh.collect_link_targets([(BASE + "post.html", page)], known)
        self.assertIn(BASE + "unknown.html", targets)
        self.assertNotIn(BASE + "known.html", targets)      # 사이트맵 글 생략
        self.assertNotIn("https://example.com/ext", targets)  # 일반 외부 생략(기본)
        self.assertTrue(any("trip.com" in t for t in targets))
        targets2 = bh.collect_link_targets([(BASE + "post.html", page)], known,
                                           check_external=True)
        self.assertIn("https://example.com/ext", targets2)

    def test_analyze_skips_known_and_external(self):
        checked = []
        def checker(u):
            checked.append(u)
            return 404
        html = f"""<html><body><h1>글</h1>
        <a href="{BASE}known.html">내부</a>
        <a href="https://example.com/gone">외부</a></body></html>"""
        post = bh.analyze_html(html, BASE + "post.html", checker,
                               check_external=False,
                               known_urls={(BASE + "known.html").rstrip("/")})
        self.assertEqual(checked, [])  # 둘 다 상태 확인 생략
        self.assertEqual(post["broken_internal_links"], [])
        self.assertEqual(post["affiliate_problems"], [])



class TestIncremental(unittest.TestCase):
    def test_sitemap_entries_lastmod(self):
        xml = """<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
        <url><loc>https://www.omniscient.kr/2026/09/a.html</loc>
        <lastmod>2026-12-29T01:00:00Z</lastmod></url>
        <url><loc>https://www.omniscient.kr/2026/09/b.html</loc></url></urlset>"""
        entries = bh.parse_sitemap_entries(xml)
        self.assertEqual(entries[0][1], "2026-12-29T01:00:00Z")
        self.assertEqual(entries[1][1], "")

    def _cached_post(self):
        post = load("good.html", "osaka-hotel.html")
        post["lastmod"] = "2026-12-29T01:00:00Z"
        return {k: v for k, v in post.items() if not k.startswith("_")}

    def test_reusable_only_when_lastmod_same(self):
        cached = self._cached_post()
        self.assertTrue(bh.reusable_post(cached, "2026-12-29T01:00:00Z"))
        self.assertFalse(bh.reusable_post(cached, "2026-12-29T02:00:00Z"))  # 수정됨
        self.assertFalse(bh.reusable_post(cached, ""))  # lastmod 없으면 재검사
        self.assertFalse(bh.reusable_post(None, "2026-12-29T01:00:00Z"))
        old = dict(cached); old.pop("body_top_tokens")
        self.assertFalse(bh.reusable_post(old, "2026-12-29T01:00:00Z"))  # 구버전 캐시

    def test_duplicates_from_cached_tokens(self):
        good = load("good.html", "osaka-hotel.html")
        cached = self._cached_post()
        cached["url"] = BASE + "osaka-hotel-copy.html"
        restored = bh.restore_cached_post(cached)
        pairs = bh.find_duplicates([good, restored])
        self.assertEqual(len(pairs), 1)
        self.assertGreater(pairs[0]["similarity"], 90)

    def test_link_cache_ttl(self):
        from datetime import datetime, timedelta, timezone
        now = datetime(2026, 12, 29, tzinfo=timezone.utc)
        prev = {"link_cache": {
            "https://kr.trip.com/hotels": {
                "status": 200,
                "checked_at": (now - timedelta(days=3)).isoformat()},
            "https://kr.trip.com/flights": {
                "status": 200,
                "checked_at": (now - timedelta(days=10)).isoformat()},
        }}
        fresh = bh.fresh_link_cache(prev, ttl_days=7, now=now)
        self.assertIn("https://kr.trip.com/hotels", fresh)       # 3일 전 재사용
        self.assertNotIn("https://kr.trip.com/flights", fresh)   # 10일 전 만료

    def test_patch_reused_broken_link(self):
        cached = self._cached_post()
        cached["link_targets"] = [BASE + "gone.html"]
        cached["broken_internal_links"] = []
        checker = bh.LinkChecker(delay=0, sleep=lambda x: None,
                                 seed_cache={BASE + "gone.html": 404})
        patched = bh.patch_reused_link_status(cached, checker)
        self.assertEqual(patched["broken_internal_links"][0]["status"], 404)
        self.assertEqual(patched["score"], cached["score"] - 5)
        self.assertIn("깨진 내부링크 1개", patched["issues"])

    def test_dashboard_shows_incremental_counts(self):
        good = load("good.html", "osaka-hotel.html")
        report = bh.build_report([good], [], newly_checked=1, reused=389)
        self.assertEqual(report["summary"]["newly_checked_posts"], 1)
        self.assertEqual(report["summary"]["reused_posts"], 389)
        dash = bh.render_dashboard(report)
        self.assertIn("이번에 새로 검사", dash)
        self.assertIn("캐시 재사용", dash)

    def test_cache_fields_no_sensitive(self):
        cached = self._cached_post()
        self.assertTrue(cached["content_hash"])
        blob = json.dumps(cached, ensure_ascii=False).lower()
        for kw in ("allianceid", "mylink_id", "11866842", "11443807"):
            self.assertNotIn(kw, blob)

if __name__ == "__main__":
    unittest.main(verbosity=2)
