#!/usr/bin/env python3
"""Verified, source-specific collectors for scholarly articles and sermons.

These feeds are deliberately separate from ``official_fatwas.py``.  Neither
source below exposes an explicit fatwa corpus, so an item is retained as the
material it actually is (``a`` article or ``k`` sermon), never relabelled as a
fatwa.  The app only consults these feeds as attributed secondary material.

The source contract is conservative:
* list URLs, item URLs and any redirects are host allow-listed;
* durable source-native IDs are used for deduplication;
* Alukah items must state the named author on the scholar's hosted page;
* malformed, un-attributed, tiny, or out-of-scope material is not published;
* a failed scan writes neither state nor news (the caller plans before writing).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import html as html_mod
import re
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup, Comment

from collector_common import CollectionError, Http, clean_text, host_is_allowed, snippet


@dataclass(frozen=True)
class Material:
    """One source-authenticated, answer-eligible scholarly material item."""

    identity: str
    kind: str  # App library type: a = article, k = sermon
    title: str
    body: str
    canonical_url: str
    author: str
    published: str = ""

    def validate(self, *, source_hosts: Iterable[str]) -> None:
        if self.kind not in ("a", "k"):
            raise CollectionError(f"invalid material type for {self.identity}: {self.kind}")
        if not self.identity or len(self.identity) > 300:
            raise CollectionError("missing or implausible stable identity")
        if len(re.sub(r"\s+", "", self.title)) < 3:
            raise CollectionError(f"empty title for {self.identity}")
        if len(re.sub(r"\s+", "", self.body)) < 280:
            raise CollectionError(f"too little source text for {self.identity}")
        if not self.author.strip():
            raise CollectionError(f"missing author attribution for {self.identity}")
        if not host_is_allowed(self.canonical_url, source_hosts):
            raise CollectionError(f"untrusted canonical URL for {self.identity}: {self.canonical_url}")


@dataclass(frozen=True)
class MaterialScan:
    records: list[Material]
    discovered: set[str]
    diagnostics: dict[str, Any]


class ScholarlySource:
    key: str
    source_info: dict[str, Any]
    source_hosts: tuple[str, ...]
    cadence: str = "daily"
    max_new: int = 30

    def __init__(self) -> None:
        self.http = Http(self.source_hosts)

    def scan(self) -> MaterialScan:  # pragma: no cover - concrete source contract
        raise NotImplementedError

    def scan_new(self, known: set[str]) -> MaterialScan:  # pragma: no cover
        raise NotImplementedError

    def verify(self, scan: MaterialScan) -> None:
        identities: set[str] = set()
        for record in scan.records:
            if record.identity in identities:
                raise CollectionError(f"{self.key}: duplicate stable identity {record.identity}")
            identities.add(record.identity)
            if record.identity not in scan.discovered:
                raise CollectionError(f"{self.key}: emitted material was not discovered: {record.identity}")
            record.validate(source_hosts=self.source_hosts)
        if not scan.discovered:
            raise CollectionError(f"{self.key}: source returned no stable entries; refusing to advance state")


_AR_DIACRITICS = re.compile(r"[\u064b-\u065f\u0670\u0640]")


def norm_ar(value: str) -> str:
    value = _AR_DIACRITICS.sub("", value or "")
    value = value.replace("أ", "ا").replace("إ", "ا").replace("آ", "ا").replace("ى", "ي")
    return re.sub(r"\s+", " ", value).strip()


def soup_text(element: Any) -> str:
    # BeautifulSoup's separator keeps adjacent paragraphs distinct before the
    # common cleaner normalizes them to readable, indexed plain text.
    return clean_text(str(element))


def arabic_date(value: str) -> str:
    """Keep a source date, without pretending a Hijri date is Gregorian."""
    value = re.sub(r"\s+", " ", value or "").strip()
    return value[:80]


class AlQaseer(ScholarlySource):
    """Abdullah al-Qaseer's explicitly authored Alukah articles and sermons."""

    key = "qaseer"
    source_hosts = ("www.alukah.net", "alukah.net")
    source_info = {
        "id": key,
        "name": "الشيخ عبدالله بن صالح القصيِّر",
        "kind": "hosted-scholar-page",
        "official_url": "https://www.alukah.net/web/alqseer",
        "scope": "مقالات وخطب من صفحة الشيخ في شبكة الألوكة؛ ليست قسماً للفتاوى",
        "identity_scheme": "qaseer:<article|sermon>:<Alukah numeric content ID>",
        "attribution": "شبكة الألوكة — صفحة الشيخ عبدالله بن صالح القصيِّر",
    }
    author = "الشيخ عبدالله بن صالح القصيِّر"
    # Stable personal-page category IDs verified from the site's own navigation.
    categories = (("10118", "a", "article"), ("10849", "k", "sermon"))

    def _category_url(self, category: str, page: int = 1) -> str:
        # Alukah redirects the capitalised navigation form to this lowercase
        # canonical path.  The shared HTTP client rejects redirects by policy.
        suffix = "" if page == 1 else f"page/{page}/"
        return f"https://www.alukah.net/web/alqseer/{category}/{suffix}"

    def _page_count(self, page: str, category: str) -> int:
        parsed = BeautifulSoup(page, "html.parser")
        pages = [1]
        for link in parsed.select(".Pager a[href]"):
            match = re.search(rf"/Web/alqseer/{re.escape(category)}/Page/(\d+)/", link.get("href", ""), re.I)
            if match:
                pages.append(int(match.group(1)))
        limit = max(pages)
        if limit > 100:
            raise CollectionError(f"qaseer: implausible pagination for category {category}: {limit}")
        return limit

    def _listing(self, category: str, *, all_pages: bool) -> list[tuple[str, str, str]]:
        first = self.http.text(self._category_url(category)) or ""
        limit = self._page_count(first, category) if all_pages else 1
        rows: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for page_no in range(1, limit + 1):
            page = first if page_no == 1 else (self.http.text(self._category_url(category, page_no)) or "")
            parsed = BeautifulSoup(page, "html.parser")
            found = 0
            for link in parsed.select("a[href]"):
                href = link.get("href", "")
                # A list item includes the category then a durable numeric content
                # ID.  Requiring both blocks unrelated sidebar links.
                m = re.search(rf"/web/alqseer/{re.escape(category)}/(\d+)/(?:[^?#/]*)", href, re.I)
                if not m:
                    continue
                ident = m.group(1)
                title = link.get_text(" ", strip=True)
                if not title or ident in seen:
                    continue
                seen.add(ident)
                rows.append((ident, title, urljoin("https://www.alukah.net", href)))
                found += 1
            if found < 1:
                raise CollectionError(f"qaseer: category {category} page {page_no} had no valid item rows")
        return rows

    def _item(self, ident: str, expected_title: str, canonical: str, kind: str, label: str) -> Material | None:
        raw = self.http.text(canonical) or ""
        parsed = BeautifulSoup(raw, "html.parser")
        intro = parsed.select_one(".content-info-wrapper .introduction")
        body = parsed.select_one("#ArticleContent [itemprop='articleBody']") or parsed.select_one("#ArticleContent")
        h1 = parsed.select_one("h1")
        if intro is None or body is None or h1 is None:
            # Some older entries in the "خطب" list are audio-only upload pages
            # (they identify a lecturer and offer files, but publish no sermon
            # text).  They cannot be searched or quoted as written material;
            # exclude that known source form rather than inventing a transcript.
            page_text = norm_ar(parsed.get_text(" ", strip=True))
            if norm_ar(self.author) in page_text and "المحاضر" in page_text:
                return None
            raise CollectionError(f"qaseer: item {ident} lacks expected authored-content structure")
        intro_text = norm_ar(intro.get_text(" ", strip=True))
        if norm_ar(self.author) not in intro_text:
            # The hosted category can contain an occasional homonymous guest
            # contribution.  It is authentic Alukah content but not this
            # scholar's material, so it is safely excluded rather than claimed.
            return None
        title = h1.get_text(" ", strip=True)
        if norm_ar(title) != norm_ar(expected_title):
            raise CollectionError(f"qaseer: title mismatch for {ident}")
        # ArticleBody commonly repeats the page H1 in a decorated H2.  Remove
        # that node structurally: slicing by raw character count corrupts Arabic
        # titles when the displayed copy differs only in diacritics.
        heading = body.find(["h1", "h2"])
        if heading is not None and norm_ar(heading.get_text(" ", strip=True)) == norm_ar(title):
            heading.decompose()
        text = soup_text(body)
        if len(re.sub(r"\s+", "", text)) < 280:
            return None
        date_match = re.search(r"تاريخ\s+الإضافة\s*:\s*(.*?)(?=\s+الزيارات\s*:|$)", intro.get_text(" ", strip=True))
        published = arabic_date(date_match.group(1) if date_match else "")
        return Material(
            identity=f"qaseer:{label}:{ident}", kind=kind, title=title, body=text,
            canonical_url=canonical, author=self.author, published=published,
        )

    def _discover(self, *, all_pages: bool) -> list[tuple[str, str, str, str, str]]:
        out: list[tuple[str, str, str, str, str]] = []
        for category, kind, label in self.categories:
            for ident, title, url in self._listing(category, all_pages=all_pages):
                out.append((f"qaseer:{label}:{ident}", title, url, kind, label))
        identities = [x[0] for x in out]
        if len(identities) != len(set(identities)):
            raise CollectionError("qaseer: duplicate listing identity")
        return out

    def all_materials(self) -> list[Material]:
        """One-time importer used to build the reviewed initial app catalogue."""
        records: list[Material] = []
        for identity, title, url, kind, label in self._discover(all_pages=True):
            item = self._item(identity.rsplit(":", 1)[-1], title, url, kind, label)
            if item is not None:
                records.append(item)
        return records

    def scan(self) -> MaterialScan:
        found = self._discover(all_pages=True)
        return MaterialScan([], {x[0] for x in found}, {"listed": len(found), "scope": "complete article/sermon listings"})

    def scan_new(self, known: set[str]) -> MaterialScan:
        # The two category pages are newest-first.  A daily scan of page one is
        # intentionally bounded; the Action treats an unsafe burst as a failure.
        found = self._discover(all_pages=False)
        identities = {x[0] for x in found}
        unseen = [x for x in found if x[0] not in known]
        if len(unseen) > self.max_new:
            raise CollectionError(f"qaseer: {len(unseen)} unseen items exceed safe window {self.max_new}")
        records: list[Material] = []
        skipped = 0
        for identity, title, url, kind, label in unseen:
            item = self._item(identity.rsplit(":", 1)[-1], title, url, kind, label)
            if item is None:
                skipped += 1
            else:
                records.append(item)
        return MaterialScan(records, identities, {"listed_window": len(found), "new": len(unseen), "published": len(records), "skipped_short": skipped})


class AlAbbaad(ScholarlySource):
    """Article material from Abdul Muhsin al-Abbaad's official site."""

    key = "abbaad"
    source_hosts = ("al-abbaad.com", "www.al-abbaad.com")
    source_info = {
        "id": key,
        "name": "الشيخ عبدالمحسن بن حمد العباد البدر",
        "kind": "official-site",
        "official_url": "https://al-abbaad.com/articles",
        "scope": "المقالات المنشورة في الموقع الرسمي؛ ليست فتاوى مصنفة",
        "identity_scheme": "abbaad:article:<official article path ID>",
        "attribution": "الموقع الرسمي للشيخ عبدالمحسن بن حمد العباد البدر",
    }
    author = "الشيخ عبدالمحسن بن حمد العباد البدر"
    # News/reaction pieces are not an appropriate answer corpus even when the
    # page is authentic.  This filter is deliberately narrow and title-based so
    # ordinary authored scholarly articles remain discoverable and attributable.
    excluded_title = re.compile(r"(?:^|\s)(?:من\s+ذكرياتي|تنبيه(?:ات)?\s+على\s+خبر|تنبيه\s+على\s+خطأ|الدولة\s+الداعشية|الخلافة\s+الداعشية|رد\s+اعتداء|المؤتمرون\s+في\s+الشيشان)", re.I)

    def _page_count(self, page: str) -> int:
        parsed = BeautifulSoup(page, "html.parser")
        offsets = [0]
        for link in parsed.select("a[href*='page=']"):
            m = re.search(r"[?&]page=(\d+)", html_mod.unescape(link.get("href", "")))
            if m:
                offsets.append(int(m.group(1)))
        last = max(offsets)
        if last % 20 or last > 10_000:
            raise CollectionError(f"abbaad: invalid article pagination endpoint: {last}")
        return (last // 20) + 1

    @staticmethod
    def _listing_rows(page: str) -> list[tuple[str, str, str]]:
        parsed = BeautifulSoup(page, "html.parser")
        out: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for link in parsed.select("a[href]"):
            href = link.get("href", "")
            # Older official rows use date-shaped paths such as
            # /articles/135-1436-04-13; the whole numeric-hyphen segment is
            # the source's durable article identifier.
            m = re.fullmatch(r"/articles/(\d+(?:-\d+)*)", href)
            if not m:
                continue
            ident = m.group(1)
            title = link.get_text(" ", strip=True)
            if not title or ident in seen:
                continue
            seen.add(ident)
            out.append((ident, title, urljoin("https://al-abbaad.com", href)))
        return out

    def _listing_page(self, number: int) -> tuple[str, list[tuple[str, str, str]]]:
        """Read one official listing page with a bounded, semantic retry.

        The site occasionally answers HTTP 200 with the shared template but no
        article rows (the 2026-12-17 scheduled run was one such response).  A
        transport retry cannot see that problem, so validate the page shape here
        before accepting it.  The second URL is the site's own pagination form
        for offset zero; it is equivalent to the canonical first page but avoids
        reusing a stale intermediary response.  We never advance collector state
        from an empty or malformed listing.
        """
        offset = number * 20
        urls = (["https://al-abbaad.com/articles", "https://al-abbaad.com/articles?q=&page=0"]
                if number == 0 else [
                    f"https://al-abbaad.com/articles?q=&page={offset}",
                    f"https://al-abbaad.com/articles?page={offset}",
                ])
        for url in urls:
            page = self.http.text(url) or ""
            rows = self._listing_rows(page)
            if rows:
                return page, rows
        raise CollectionError(
            f"abbaad: article listing page {number + 1} had no item rows after "
            f"{len(urls)} validated official response(s)"
        )

    def _listing(self, *, all_pages: bool) -> list[tuple[str, str, str]]:
        first, first_rows = self._listing_page(0)
        pages = self._page_count(first) if all_pages else 1
        out: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for number in range(pages):
            rows = first_rows if number == 0 else self._listing_page(number)[1]
            for ident, title, item_url in rows:
                if ident not in seen:
                    seen.add(ident)
                    out.append((ident, title, item_url))
        return out

    def _item(self, ident: str, listed_title: str, canonical: str) -> Material | None:
        raw = self.http.text(canonical) or ""
        parsed = BeautifulSoup(raw, "html.parser")
        article = parsed.select_one("article.post-content-single")
        title_el = article.select_one("h2.post-title") if article else None
        if article is None or title_el is None:
            raise CollectionError(f"abbaad: article {ident} lacks expected official article structure")
        title = title_el.get_text(" ", strip=True)
        if norm_ar(title) != norm_ar(listed_title):
            raise CollectionError(f"abbaad: title mismatch for {ident}")
        if self.excluded_title.search(norm_ar(title)):
            return None
        # Delete title and malformed template comments before text extraction.
        # The latter otherwise leak literal CSS/print labels into a few official
        # article texts; the scholarly wording itself remains untouched.
        title_el.decompose()
        for comment in article.find_all(string=lambda x: isinstance(x, Comment)):
            comment.extract()
        text = soup_text(article)
        if len(re.sub(r"\s+", "", text)) < 280:
            return None
        date_match = re.search(r"\b(1[34]\d\d/[01]?\d/[0-3]?\d)\s*هـ", text)
        return Material(
            identity=f"abbaad:article:{ident}", kind="a", title=title, body=text,
            canonical_url=canonical, author=self.author,
            published=(date_match.group(1) + "هـ") if date_match else "",
        )

    def all_materials(self) -> list[Material]:
        """One-time importer used to build the reviewed initial app catalogue."""
        records: list[Material] = []
        for ident, title, url in self._listing(all_pages=True):
            item = self._item(ident, title, url)
            if item is not None:
                records.append(item)
        return records

    def scan(self) -> MaterialScan:
        found = self._listing(all_pages=True)
        return MaterialScan([], {f"abbaad:article:{x[0]}" for x in found}, {"listed": len(found), "scope": "complete official article listing"})

    def scan_new(self, known: set[str]) -> MaterialScan:
        found = self._listing(all_pages=False)
        identities = {f"abbaad:article:{x[0]}" for x in found}
        unseen = [x for x in found if f"abbaad:article:{x[0]}" not in known]
        if len(unseen) > self.max_new:
            raise CollectionError(f"abbaad: {len(unseen)} unseen items exceed safe window {self.max_new}")
        records: list[Material] = []
        skipped = 0
        for ident, title, url in unseen:
            item = self._item(ident, title, url)
            if item is None:
                skipped += 1
            else:
                records.append(item)
        return MaterialScan(records, identities, {"listed_window": len(found), "new": len(unseen), "published": len(records), "skipped_out_of_scope": skipped})


SOURCES: dict[str, type[ScholarlySource]] = {
    AlQaseer.key: AlQaseer,
    AlAbbaad.key: AlAbbaad,
}
