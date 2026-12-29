#!/usr/bin/env python3
"""샘플 픽스처 로컬 테스트 (실제 사이트 접속 없음). 실행: python3 tests/test_blog_health.py"""
import json
import sys
import tempfile
import unittest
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
