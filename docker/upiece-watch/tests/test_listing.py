import os
import unittest

from upiece_watch import listing
from upiece_watch.listing import CheckError

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures")
PAGE1_URL = listing.SOURCE_URL
PAGE2_URL = "https://www.upiece.co.kr/msheet/listfree?&page=2"
EXPECTED_IDS = [
    "13248", "18898", "20417", "31889", "51272", "4522", "34105", "50631",
    "3541", "19373", "20600", "31600", "1588", "1936", "9719",
]
NEXT_LINK = "<li class='link-next '>"


def read(name):
    with open(os.path.join(FIXTURES, name), encoding="utf-8") as f:
        return f.read()


def page1_with_link(href):
    link = f'<li><a class="num" href="{href}">2</a></li>'
    html = read("listsfree_trimmed.html")
    assert NEXT_LINK in html
    return html.replace(NEXT_LINK, link + NEXT_LINK, 1)


class FakeFetch:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, url):
        self.calls.append(url)
        value = self.pages[url]
        if isinstance(value, Exception):
            raise value
        return value


class ParseFixtureTest(unittest.TestCase):
    def setUp(self):
        self.page = listing.parse_page(read("listsfree_trimmed.html"), PAGE1_URL)

    def test_fifteen_songs_under_the_week_heading(self):
        self.assertEqual(self.page.week, "12월 5째 주")
        self.assertEqual([song["id"] for song in self.page.songs], EXPECTED_IDS)

    def test_fields_and_parts(self):
        first = self.page.songs[0]
        self.assertEqual(first["title"], "슬픈 연인")
        self.assertEqual(first["artist"], "영턱스클럽(YTC)")
        self.assertEqual(first["album"], "영턱스의 앨범 [From Dawning To Now] 수록곡 (2000.05.24)")
        self.assertEqual(first["parts"], ["2"])
        self.assertEqual(first["url"], "https://www.upiece.co.kr/cmall/item/13248")
        for song in self.page.songs[1:]:
            self.assertEqual(song["parts"], ["3"], song["id"])

    def test_single_page_and_no_warnings(self):
        self.assertEqual(self.page.current, "1")
        self.assertEqual(self.page.links, [])
        self.assertEqual(self.page.warnings, [])


class SnapshotTest(unittest.TestCase):
    def test_single_page(self):
        fetch = FakeFetch({PAGE1_URL: read("listsfree_trimmed.html")})
        snap = listing.read_snapshot(fetch, PAGE1_URL)
        self.assertEqual((snap.week, len(snap.songs), snap.pages), ("12월 5째 주", 15, 1))
        self.assertEqual(fetch.calls, [PAGE1_URL])

    def test_second_page_is_read(self):
        fetch = FakeFetch({
            PAGE1_URL: page1_with_link(PAGE2_URL),
            PAGE2_URL: read("listfree_page2_synthetic.html"),
        })
        snap = listing.read_snapshot(fetch, PAGE1_URL)
        self.assertEqual(snap.pages, 2)
        self.assertEqual(len(snap.songs), 17)
        self.assertEqual(snap.songs[-1]["id"], "99990002")
        self.assertEqual(snap.week, "12월 5째 주")
        self.assertEqual(fetch.calls, [PAGE1_URL, PAGE2_URL])

    def test_failing_second_page_fails_the_whole_check(self):
        fetch = FakeFetch({PAGE1_URL: page1_with_link(PAGE2_URL), PAGE2_URL: CheckError("HTTP 500 from source")})
        with self.assertRaises(CheckError) as ctx:
            listing.read_snapshot(fetch, PAGE1_URL)
        self.assertEqual(str(ctx.exception), "HTTP 500 from source")

    def test_empty_second_page_fails(self):
        empty = "<html><body><div class='page-nav'><ul><li><a class=\"num on\" href=\"" + PAGE2_URL + "\">2</a></li></ul></div></body></html>"
        fetch = FakeFetch({PAGE1_URL: page1_with_link(PAGE2_URL), PAGE2_URL: empty})
        with self.assertRaises(CheckError) as ctx:
            listing.read_snapshot(fetch, PAGE1_URL)
        self.assertEqual(str(ctx.exception), "page 2 has no songs")

    def test_pagination_link_off_site_fails(self):
        fetch = FakeFetch({PAGE1_URL: page1_with_link("https://example.invalid/msheet/listfree?&page=2")})
        with self.assertRaises(CheckError):
            listing.read_snapshot(fetch, PAGE1_URL)
        self.assertEqual(fetch.calls, [PAGE1_URL])

    def test_zero_songs_fails(self):
        fetch = FakeFetch({PAGE1_URL: "<html><body><h2>12월 5째 주</h2></body></html>"})
        with self.assertRaises(CheckError) as ctx:
            listing.read_snapshot(fetch, PAGE1_URL)
        self.assertEqual(str(ctx.exception), "page 1 has no songs")

    def test_missing_week_heading_keeps_songs(self):
        html = read("listsfree_trimmed.html").replace("12월 5째 주", "")
        snap = listing.read_snapshot(FakeFetch({PAGE1_URL: html}), PAGE1_URL)
        self.assertIsNone(snap.week)
        self.assertEqual(len(snap.songs), 15)

    def test_row_without_id_fails(self):
        html = read("listsfree_trimmed.html").replace('<button data-id="13248"', '<button data-id=""', 1)
        with self.assertRaises(CheckError) as ctx:
            listing.read_snapshot(FakeFetch({PAGE1_URL: html}), PAGE1_URL)
        self.assertEqual(str(ctx.exception), "song row 1 has no valid id")

    def test_row_without_title_fails(self):
        html = read("listsfree_trimmed.html").replace('class="a_title txtlimiter">슬픈 연인</a>', 'class="a_title txtlimiter"></a>', 1)
        with self.assertRaises(CheckError) as ctx:
            listing.read_snapshot(FakeFetch({PAGE1_URL: html}), PAGE1_URL)
        self.assertEqual(str(ctx.exception), "song 13248 has no title")

    def test_unknown_part_number_is_kept_and_warned(self):
        html = read("listsfree_trimmed.html").replace(
            '<span class="indicator-part on " data-no="2"></span>',
            '<span class="indicator-part on " data-no="7"></span>',
            1,
        )
        snap = listing.read_snapshot(FakeFetch({PAGE1_URL: html}), PAGE1_URL)
        self.assertEqual(snap.songs[0]["parts"], ["7"])
        self.assertEqual(listing.part_label("7"), "미확인 파트(7)")
        self.assertTrue(any("'7'" in warning for warning in snap.warnings))


if __name__ == "__main__":
    unittest.main()
