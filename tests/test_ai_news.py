"""Офлайн-тести: мережа підміняється, тож інтернет не потрібен."""
import contextlib
import gzip
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("ai_news", ROOT / "ai_news.py")
m = importlib.util.module_from_spec(spec)
sys.modules["ai_news"] = m
spec.loader.exec_module(m)

NOW = datetime.now(timezone.utc)


def rfc(d):
    return d.strftime("%a, %d %b %Y %H:%M:%S +0000")


def iso(d):
    return d.isoformat().replace("+00:00", "Z")


RSS = f"""<?xml version="1.0"?><rss version="2.0" xmlns:dc="http://purl.org/dc/elements/1.1/"
 xmlns:atom="http://www.w3.org/2005/Atom"><channel>
<atom:link rel="self" href="https://x.com/feed"/>
<item><title><![CDATA[CDATA title & more]]></title><link>https://x.com/1</link>
  <pubDate>{rfc(NOW)}</pubDate>
  <description><![CDATA[<p>Hello <b>world</b> &amp; friends</p>]]></description></item>
<item><title>dc date</title><link>https://x.com/2</link><dc:date>{iso(NOW)}</dc:date></item>
<item><title>No date</title><link>https://x.com/3</link></item>
<item><title>Garbage date</title><link>https://x.com/4</link><pubDate>not a date</pubDate></item>
<item><title>Enclosure</title><atom:link rel="enclosure" href="https://x.com/f.mp3"/>
  <link>https://x.com/6</link><pubDate>{rfc(NOW)}</pubDate></item>
</channel></rss>""".encode()

ATOM = f"""<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">
<entry><title type="html">Atom &lt;b&gt;1&lt;/b&gt;</title>
<link rel="replies" href="https://a.com/c"/><link rel="alternate" href="https://a.com/1"/>
<published>{iso(NOW)}</published><content type="html">&lt;p&gt;body&lt;/p&gt;</content></entry>
</feed>""".encode()


def item(title, i=0, date=None, source="S", link=None):
    return {"title": title, "link": link or f"https://x.com/{i}",
            "date": date if date is not None else NOW - timedelta(minutes=i),
            "summary": "", "source": source, "category": "К"}


class ParseFeedTests(unittest.TestCase):
    def test_rss_fields(self):
        items = m.parse_feed(RSS)
        self.assertEqual(len(items), 5)
        self.assertEqual(items[0]["title"], "CDATA title & more")
        self.assertEqual(items[0]["summary"], "Hello world & friends")
        self.assertIsNotNone(items[1]["date"])       # dc:date
        self.assertIsNone(items[2]["date"])          # немає дати
        self.assertIsNone(items[3]["date"])          # зіпсована дата
        self.assertEqual(items[4]["link"], "https://x.com/6")  # enclosure ігнорується

    def test_atom_fields(self):
        items = m.parse_feed(ATOM)
        self.assertEqual(items[0]["link"], "https://a.com/1")
        self.assertEqual(items[0]["title"], "Atom 1")

    def test_bom_is_accepted(self):
        self.assertEqual(len(m.parse_feed(b"\xef\xbb\xbf" + RSS)), 5)

    def test_not_a_feed_is_rejected(self):
        for blob in (b"<!DOCTYPE html><html></html>", b"  <html>", b"", b'{"a":1}',
                     gzip.compress(RSS), RSS[:100], b"Too Many Requests"):
            with self.assertRaises(Exception, msg=blob[:20]):
                m.parse_feed(blob)

    def test_clean_keeps_math_signs_and_strips_tags(self):
        self.assertEqual(m.clean("a < b > c and <b>bold</b> <!-- x -->"),
                         "a < b > c and bold")


class CollectTests(unittest.TestCase):
    def tearDown(self):
        importlib.reload(m)

    def test_fallback_urls(self):
        calls = []

        def fake(url):
            calls.append(url)
            if "bad1" in url:
                raise OSError("boom")
            if "bad2" in url:
                return b"<html>nope</html>"
            return RSS
        m.http_get = fake
        res = m.collect_feed("К", "Src", ["https://bad1", "https://bad2", "https://good"])
        self.assertEqual(len(res), 5)
        self.assertEqual(calls, ["https://bad1", "https://bad2", "https://good"])
        self.assertEqual(res[0]["source"], "Src")

    def test_all_urls_fail(self):
        m.http_get = lambda u: (_ for _ in ()).throw(OSError("down"))
        with self.assertRaises(RuntimeError) as cm:
            m.collect_feed("К", "S", ["https://a", "https://b"])
        self.assertIn("https://b", str(cm.exception))

    def test_hacker_news(self):
        def fake(url):
            return json.dumps({"hits": [
                {"objectID": "1", "title": "A", "url": "https://ex.com/a", "points": 300,
                 "num_comments": 5, "created_at": iso(NOW)},
                {"objectID": "2", "title": "No url", "url": None, "points": None,
                 "num_comments": None, "created_at": iso(NOW)},
                {"objectID": "3", "title": "Bad", "url": "javascript:alert(1)",
                 "created_at": iso(NOW)},
                {"objectID": "1", "title": "dup", "created_at": iso(NOW)},
            ]}).encode()
        m.http_get = fake
        hn = m.collect_hn()
        self.assertEqual(len(hn), 3)  # дублікати між запитами прибрано
        digest = m.build_digest(hn, [], 7)
        for i in digest["items"]:
            self.assertTrue(i["link"].startswith("http"))
        self.assertFalse(any(i["link"].startswith("javascript") for i in digest["items"]))

    def test_papers(self):
        m.http_get = lambda u: json.dumps([
            {"paper": {"id": "1", "title": "A", "summary": "<b>S</b>", "upvotes": 50},
             "publishedAt": iso(NOW)},
            {"paper": {"id": "2", "title": None, "upvotes": None}, "title": "Fallback",
             "publishedAt": iso(NOW)},
            {"paper": {}, "title": "no id"},
            {"title": "no paper"},
        ]).encode()
        res = m.collect_papers()
        self.assertEqual([p["title"] for p in res], ["A", "Fallback"])
        self.assertNotIn("_votes", res[0])


class DigestTests(unittest.TestCase):
    def test_limits_and_filters(self):
        items = [item(f"t{i}", i) for i in range(40)]
        items += [item("old", date=NOW - timedelta(days=9), source="O"),
                  {**item("undated", source="O"), "date": None},
                  item("nolink", source="O", link=""),
                  {**item("", source="O")}]
        # item() з link="" підставляє значення за замовчуванням, тому задаємо вручну
        items[-2]["link"] = ""
        digest = m.build_digest(items, ["e"], 7)
        self.assertEqual(len([i for i in digest["items"] if i["source"] == "S"]),
                         m.MAX_PER_SOURCE)
        self.assertFalse([i for i in digest["items"] if i["source"] == "O"])

    def test_empty(self):
        self.assertEqual(m.build_digest([], [], 7)["items"], [])


class PageSafetyTests(unittest.TestCase):
    def test_hostile_titles_cannot_break_out_of_script(self):
        evil = [item("x </script><script>window.PWNED=1</script> <!-- y <script> z"),
                item("Unicode ✓ 日本語 ЇЄҐі   end", 1)]
        digest = m.build_digest(evil, ["err </script> test"], 7)
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "p.html"
            m.write_page(digest, out)
            page = out.read_text(encoding="utf-8")
        self.assertEqual(page.count("</script>"), 1)
        data_part = page.split("const DATA")[1].split("const items")[0]
        self.assertNotIn("<", data_part)


class EndToEndTests(unittest.TestCase):
    def tearDown(self):
        importlib.reload(m)

    def test_main_survives_broken_sources(self):
        def fake(url):
            if "hn.algolia" in url:
                return json.dumps({"hits": [{"objectID": "9", "title": "HN", "url": "https://h.com",
                                             "points": 200, "num_comments": 1,
                                             "created_at": iso(NOW)}]}).encode()
            if "huggingface.co/api" in url:
                raise OSError("down")
            if "deepmind" in url:
                return b"<html>blocked</html>"
            return RSS
        m.http_get = fake
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "nested" / "dir" / "index.html"   # папки створюються самі
            argv, sys.argv = sys.argv, ["ai_news.py", "--out", str(out), "--days", "3"]
            o, e = io.StringIO(), io.StringIO()
            try:
                with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
                    m.main()
            finally:
                sys.argv = argv
            self.assertTrue(out.exists())
            self.assertIn("Готово:", o.getvalue())
            self.assertIn("Google DeepMind", e.getvalue())
            self.assertIn("HF Papers", e.getvalue())


if __name__ == "__main__":
    unittest.main()
