"""Discover and download the current teachers/groups/rooms timetable pages.

https://leqtori.gtu.ge/ redirects to the page of the current period, for example
https://leqtori.gtu.ge/2026__2027/I/B/info. That page links the weekly FET exports
(hosted on leqtori.gtu.ge:9000) whose file names change every week, so the links are
found by their visible labels instead of being hard-coded.
"""

from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path

from .fet import clean

START_URL = "https://leqtori.gtu.ge/"
USER_AGENT = "gtu_timetable_parser/1.0 (+https://leqtori.gtu.ge/)"

# Link labels on the info page ("პედაგოგები / Teachers" etc.).
VIEW_LABELS = {
    "teachers": ("პედაგოგები", "teachers"),
    "groups": ("ჯგუფები", "groups"),
    "rooms": ("აუდიტორიები", "rooms"),
}
VIEWS = tuple(VIEW_LABELS)

ROMAN = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100}


@dataclass
class Page:
    url: str
    html: str
    last_modified: str | None = None


@dataclass
class Sources:
    info: Page
    views: dict[str, Page]
    period: str  # e.g. "2026__2027/I/B"
    week: int | None
    week_label: str | None
    links: dict[str, str] = field(default_factory=dict)


def _quote(url: str) -> str:
    # Hrefs on the info page mix pre-encoded (%20) and raw non-ASCII characters.
    return urllib.parse.quote(url, safe=":/?&=#%+,;@")


def fetch(url: str, retries: int = 3, timeout: float = 120) -> Page:
    last_error: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(_quote(url), headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                charset = resp.headers.get_content_charset() or "utf-8"
                if charset.lower().replace("-", "") == "utf8":
                    charset = "utf-8-sig"  # the FET exports start with a BOM
                return Page(resp.geturl(), raw.decode(charset), resp.headers.get("Last-Modified"))
        except OSError as e:
            last_error = e
            time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"failed to download {url}: {last_error}")


WEEK_KA_RE = re.compile(r"\b([IVXLC]+|\d+)\s+კვირის ცხრილი", re.IGNORECASE)
WEEK_EN_RE = re.compile(r"\bWeek\s+([IVXLC]+|\d+)\b", re.IGNORECASE)
BLOCK_TAGS = frozenset({"p", "div", "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "td", "th", "section", "article", "header", "footer"})


@dataclass
class _WeekSection:
    week: int | None = None
    week_label: str | None = None
    links: dict[str, str] = field(default_factory=dict)


class _InfoParser(HTMLParser):
    """Collect timetable week headings and view links in DOM order."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.sections: list[_WeekSection] = []
        self._cur = _WeekSection()
        self._skip_depth = 0
        self._a_href: str | None = None
        self._a_text: list[str] = []
        self._text: list[str] = []

    def _push_section(self, week: int | None = None, week_label: str | None = None) -> None:
        if self._cur.week is not None or self._cur.links:
            self.sections.append(self._cur)
        self._cur = _WeekSection(week=week, week_label=week_label)

    def _flush_text(self) -> None:
        if not self._text:
            return
        text = clean("".join(self._text))
        self._text.clear()
        if not text:
            return
        matches = list(WEEK_KA_RE.finditer(text)) or list(WEEK_EN_RE.finditer(text))
        for m in matches:
            self._push_section(_parse_week_num(m.group(1)), m.group(0))

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag == "a":
            self._flush_text()
            self._a_href = dict(attrs).get("href")
            self._a_text = []
        elif tag in BLOCK_TAGS or tag == "br":
            self._flush_text()

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth:
            return
        if tag == "a" and self._a_href is not None:
            text = clean("".join(self._a_text))
            href = urllib.parse.urljoin(self.base_url, self._a_href)
            self._a_href = None
            for view, (label_ka, label_en) in VIEW_LABELS.items():
                if label_ka in text or text.lower().startswith(label_en):
                    if view in self._cur.links:
                        self._push_section()
                    self._cur.links[view] = href
                    break
        elif tag in BLOCK_TAGS:
            self._flush_text()

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._a_href is not None:
            self._a_text.append(data)
        else:
            self._text.append(data)

    def close(self):
        super().close()
        self._flush_text()
        if self._cur.week is not None or self._cur.links:
            self.sections.append(self._cur)
            self._cur = _WeekSection()


def period_from_url(url: str) -> str:
    """'https://leqtori.gtu.ge/2026__2027/I/B/info' -> '2026__2027/I/B'."""
    parts = [p for p in urllib.parse.urlparse(url).path.split("/") if p]
    if parts and parts[-1] == "info":
        parts = parts[:-1]
    if not parts or not re.fullmatch(r"\d{4}_+\d{4}", parts[0]):
        raise ValueError(f"cannot read the academic period from {url!r}")
    return "/".join(parts)


def _roman(s: str) -> int | None:
    total = 0
    for i, ch in enumerate(s):
        v = ROMAN.get(ch)
        if v is None:
            return None
        total += -v if i + 1 < len(s) and ROMAN.get(s[i + 1], 0) > v else v
    return total


def _parse_week_num(token: str) -> int | None:
    return int(token) if token.isdigit() else _roman(token.upper())


def _week_from_links(links: dict[str, str]) -> int | None:
    for view in ("groups", "teachers", "rooms"):
        url = links.get(view)
        if not url:
            continue
        m = re.search(r"_(\d+)\.html$", urllib.parse.unquote(url))
        if m:
            return int(m.group(1))
    return None


def discover(info: Page) -> tuple[dict[str, str], int | None, str | None]:
    """Select the highest/latest complete week section from the info page."""
    parser = _InfoParser(info.url)
    parser.feed(info.html)
    parser.close()

    complete: list[_WeekSection] = []
    for sec in parser.sections:
        if all(v in sec.links for v in VIEWS):
            if sec.week is None:
                sec.week = _week_from_links(sec.links)
            complete.append(sec)

    if not complete:
        best_partial = max(parser.sections, key=lambda s: len(s.links), default=_WeekSection())
        missing = [v for v in VIEWS if v not in best_partial.links]
        raise RuntimeError(f"links not found on {info.url}: {', '.join(missing)}")

    _, chosen = max(
        enumerate(complete),
        key=lambda item: (item[1].week if item[1].week is not None else -1, item[0]),
    )
    return chosen.links, chosen.week, chosen.week_label


def find_view_links(info: Page) -> dict[str, str]:
    links, _, _ = discover(info)
    return links


def find_week(info: Page, links: dict[str, str]) -> tuple[int | None, str | None]:
    chosen_links, week, week_label = discover(info)
    if links == chosen_links:
        return week, week_label
    inferred = _week_from_links(links)
    return (inferred, None) if inferred is not None else (week, week_label)


def download(start_url: str = START_URL) -> Sources:
    info = fetch(start_url)
    links, week, week_label = discover(info)
    views = {view: fetch(url) for view, url in links.items()}
    return Sources(info, views, period_from_url(info.url), week, week_label, links)


def save(sources: Sources, directory: Path) -> None:
    """Store the downloaded pages so a run can be repeated offline with load()."""
    directory.mkdir(parents=True, exist_ok=True)
    meta = asdict(sources)
    for name, page in [("info", sources.info), *sources.views.items()]:
        (directory / f"{name}.html").write_text(page.html, encoding="utf-8")
    for page in [meta["info"], *meta["views"].values()]:
        del page["html"]
    (directory / "sources.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def load(directory: Path) -> Sources:
    meta = json.loads((directory / "sources.json").read_text(encoding="utf-8"))

    def page(name: str, m: dict) -> Page:
        return Page(m["url"], (directory / f"{name}.html").read_text(encoding="utf-8-sig"),
                    m.get("last_modified"))

    return Sources(
        info=page("info", meta["info"]),
        views={v: page(v, m) for v, m in meta["views"].items()},
        period=meta["period"],
        week=meta["week"],
        week_label=meta["week_label"],
        links=meta["links"],
    )
