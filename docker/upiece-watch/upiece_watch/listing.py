"""Read the weekly sheet list page by page: songs, parts and the week heading."""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen

SOURCE_URL = "https://www.upiece.co.kr/msheet/listsfree"
ITEM_URL = "https://www.upiece.co.kr/cmall/item/{}"
USER_AGENT = "upiece-watch/1.0 (weekly sheet list checker)"
FETCH_TIMEOUT = 30
PART_NAMES = {
    "1": "밴드스코어",
    "2": "피아노",
    "3": "멜로디",
    "4": "관악기",
    "6": "기타",
    "8": "현악기",
}
VOID_TAGS = frozenset(
    ("area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr")
)
HEADING_TAGS = frozenset(("h1", "h2", "h3", "h4", "h5", "h6"))
WEEK_RE = re.compile(r"(\d{1,2})\s*월\s*(\d{1,2})\s*째\s*주")


class CheckError(Exception):
    """The list could not be read in full, so the saved state must not change."""


@dataclass
class Page:
    url: str
    week: str | None
    songs: list
    current: str | None
    links: list
    warnings: list = field(default_factory=list)


@dataclass
class Snapshot:
    week: str | None
    songs: list
    pages: int
    warnings: list


def part_label(number):
    return PART_NAMES.get(number) or f"미확인 파트({number or '?'})"


class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag, attrs):
        self.tag = tag
        self.attrs = {name: value or "" for name, value in attrs}
        self.children = []

    def classes(self):
        return self.attrs.get("class", "").split()

    def walk(self):
        for child in self.children:
            if isinstance(child, _Node):
                yield child
                yield from child.walk()

    def text(self):
        return " ".join("".join(self._raw_text()).split())

    def _raw_text(self):
        for child in self.children:
            if isinstance(child, str):
                yield child
            else:
                yield from child._raw_text()


class _TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document", ())
        self._open = [self.root]

    def handle_starttag(self, tag, attrs):
        node = _Node(tag, attrs)
        self._open[-1].children.append(node)
        if tag not in VOID_TAGS:
            self._open.append(node)

    def handle_startendtag(self, tag, attrs):
        self._open[-1].children.append(_Node(tag, attrs))

    def handle_endtag(self, tag):
        for depth in range(len(self._open) - 1, 0, -1):
            if self._open[depth].tag == tag:
                del self._open[depth:]
                return

    def handle_data(self, data):
        self._open[-1].children.append(data)


def parse_page(html, url):
    builder = _TreeBuilder()
    builder.feed(html)
    builder.close()
    nodes = list(builder.root.walk())
    warnings = []
    songs = [
        _parse_row(row, position, warnings)
        for position, row in enumerate((n for n in nodes if "list-row" in n.classes()), 1)
    ]
    current, links = _pagination(nodes, url)
    return Page(url, _find_week(nodes), songs, current, links, warnings)


def _parse_row(row, position, warnings):
    button = next((n for n in row.walk() if n.tag == "button" and "hov-part" in n.classes()), None)
    item_id = button.attrs.get("data-id", "").strip() if button else ""
    if not re.fullmatch(r"\d+", item_id):
        raise CheckError(f"song row {position} has no valid id")
    title = _text_of(row, "a_title")
    if not title:
        raise CheckError(f"song {item_id} has no title")
    parts = []
    for node in row.walk():
        if node.tag == "span" and {"indicator-part", "on"} <= set(node.classes()):
            number = node.attrs.get("data-no", "").strip()
            if number not in PART_NAMES:
                warnings.append(f"song {item_id}: unknown part number {number!r} kept as {part_label(number)}")
            if number not in parts:
                parts.append(number)
    return {
        "id": item_id,
        "title": title,
        "artist": _text_of(row, "a_artist"),
        "album": _text_of(row, "a_album"),
        "parts": parts,
        "url": ITEM_URL.format(item_id),
    }


def _text_of(root, css_class):
    for node in root.walk():
        if node.tag == "a" and css_class in node.classes():
            return node.text()
    return ""


def _find_week(nodes):
    for node in nodes:
        if node.tag in HEADING_TAGS:
            match = WEEK_RE.search(node.text())
            if match:
                return f"{int(match.group(1))}월 {int(match.group(2))}째 주"
    return None


def _pagination(nodes, page_url):
    current, links = None, []
    for nav in (n for n in nodes if "page-nav" in n.classes()):
        for link in nav.walk():
            if link.tag != "a" or "num" not in link.classes():
                continue
            label = link.text()
            if "on" in link.classes():
                current = label
            elif label and link.attrs.get("href", "").strip():
                links.append((label, urljoin(page_url, link.attrs["href"].strip())))
    return current, links


def read_snapshot(fetch, source_url=SOURCE_URL):
    """Read page 1 and every page its pagination links to; any failing page raises CheckError."""
    pages = _crawl(fetch, source_url)
    by_id = {}
    warnings = []
    for page in pages:
        warnings.extend(page.warnings)
        for song in page.songs:
            known = by_id.get(song["id"])
            if known is None:
                by_id[song["id"]] = dict(song, parts=list(song["parts"]))
                continue
            for number in song["parts"]:
                if number not in known["parts"]:
                    known["parts"].append(number)
    week = next((page.week for page in pages if page.week), None)
    return Snapshot(week, list(by_id.values()), len(pages), warnings)


def _crawl(fetch, source_url):
    first = parse_page(fetch(source_url), source_url)
    pages = [first]
    seen = {first.current}
    queue = list(first.links)
    origin = urlsplit(source_url).netloc
    while queue:
        label, url = queue.pop(0)
        if label in seen:
            continue
        seen.add(label)
        if urlsplit(url).netloc != origin:
            raise CheckError(f"pagination link {label} leaves the source site")
        page = parse_page(fetch(url), url)
        pages.append(page)
        queue.extend(page.links)
    for number, page in enumerate(pages, 1):
        if not page.songs:
            raise CheckError(f"page {number} has no songs")
    return pages


def fetch_text(url):
    request = Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
    try:
        with urlopen(request, timeout=FETCH_TIMEOUT) as response:
            body = response.read()
            charset = response.headers.get_content_charset() or "utf-8"
    except HTTPError as exc:
        raise CheckError(f"HTTP {exc.code} from source") from None
    except (URLError, HTTPException, OSError, ValueError) as exc:
        reason = exc.reason if isinstance(exc, URLError) else type(exc).__name__
        raise CheckError(f"request failed: {reason}") from None
    try:
        return body.decode(charset)
    except (LookupError, UnicodeDecodeError):
        raise CheckError("source page is not readable text") from None
