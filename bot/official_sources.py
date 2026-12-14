#!/usr/bin/env python3
"""Source-specific, allow-listed collectors for newly published fatwas only.

These collectors deliberately do not ingest books, unaffiliated mirrors, social
posts, or arbitrary URLs.  Each source returns stable source IDs and a payload
whose provenance is kept in the news envelope.
"""
from __future__ import annotations

from dataclasses import dataclass
from concurrent.futures import ThreadPoolExecutor, as_completed
import html
import re
from typing import Any, Iterable
from urllib.parse import quote

from collector_common import CollectionError, Fatwa, Http, clean_text, div_by_id, qa


@dataclass(frozen=True)
class Scan:
    records: list[Fatwa]
    discovered: set[str]
    diagnostics: dict[str, Any]


class OfficialSource:
    key: str
    source_info: dict[str, Any]
    source_hosts: tuple[str, ...]
    audio_hosts: tuple[str, ...]
    cadence: str = "daily"
    max_new: int = 60

    def __init__(self) -> None:
        self.http = Http(self.source_hosts)

    def scan(self) -> Scan:  # pragma: no cover - implemented by sources
        raise NotImplementedError

    def verify(self, scan: Scan) -> None:
        identities: set[str] = set()
        for record in scan.records:
            if record.identity in identities:
                raise CollectionError(f"{self.key}: duplicate stable identity {record.identity}")
            identities.add(record.identity)
            if record.identity not in scan.discovered:
                raise CollectionError(f"{self.key}: emitted record was not discovered: {record.identity}")
            record.validate(source_hosts=self.source_hosts, audio_hosts=self.audio_hosts)
        if len(scan.discovered) < 1:
            raise CollectionError(f"{self.key}: source returned no stable entries; refusing to advance state")


class Muqbil(OfficialSource):
    key = "muqbil"
    source_hosts = ("muqbel.net", "www.muqbel.net")
    audio_hosts = ("muqbel.net", "www.muqbel.net")
    source_info = {
        "id": key,
        "name": "الشيخ مقبل بن هادي الوادعي رحمه الله",
        "kind": "official-site",
        "official_url": "https://muqbel.net/fatwa.php",
        "scope": "فتاوى الموقع فقط؛ لا الكتب",
        "identity_scheme": "muqbil:fatwa:<official numeric fatwa_id>",
    }
    # The site places the newest archive entries in the first listing pages. We
    # continue through two settled pages, instead of trusting only page zero.
    probe_pages = 12

    def _listing(self, part: int) -> list[int]:
        suffix = "" if part == 0 else f"?part={part}"
        page = self.http.text("https://muqbel.net/fatwa.php" + suffix)
        ids = list(dict.fromkeys(int(x) for x in re.findall(r'href="fatwa\.php\?fatwa_id=(\d+)"', page or "")))
        if len(ids) < 3:
            raise CollectionError(f"muqbil: listing page {part} did not contain expected fatwa IDs")
        return ids

    def _item(self, item_id: int) -> Fatwa:
        url = f"https://muqbel.net/fatwa.php?fatwa_id={item_id}"
        page = self.http.text(url)
        title_match = re.search(r"<h1[^>]*>(.*?)</h1>", page or "", re.S | re.I)
        title = clean_text(title_match.group(1)) if title_match else ""
        question_match = re.search(r"<dt>\s*نص السؤال:\s*</dt>\s*<dd>(.*?)</dd>", page or "", re.S)
        answer_match = re.search(r"<dt>\s*نص الإجابة:</dt>\s*<dd>(.*?)</dd>\s*</dl>", page or "", re.S)
        question = clean_text(question_match.group(1)) if question_match else ""
        answer = clean_text(answer_match.group(1)) if answer_match else ""
        answer = answer.partition("--------------")[0].strip()
        audio_match = re.search(r'<audio[^>]+src="([^"]+\.(?:mp3|m4a))"', page or "", re.I)
        audio = html.unescape(audio_match.group(1)) if audio_match else ""
        # A listed question without an answer is not published and remains
        # unacknowledged, so a later answered version is collected.
        return Fatwa(
            identity=f"muqbil:fatwa:{item_id}", title=title, body=qa(question, answer),
            canonical_url=url, audio_url=audio,
        )

    def scan(self) -> Scan:
        discovered: set[str] = set()
        candidates: list[int] = []
        settled = 0
        page_counts: list[int] = []
        # The runner itself determines unknown IDs from state.  Here we expose
        # a bounded newest window, which will then be compared against state.
        for part in range(self.probe_pages):
            ids = self._listing(part)
            page_counts.append(len(ids))
            for item_id in ids:
                identity = f"muqbil:fatwa:{item_id}"
                if identity not in discovered:
                    discovered.add(identity)
                    candidates.append(item_id)
            # All entries are returned so caller can decide settledness from its state.
        # Fetch is intentionally deferred by `collect_new` in the runner; scan
        # returns no records because `scan_new` has the state-aware probe.
        return Scan([], discovered, {"pages": len(page_counts), "page_sizes": page_counts, "candidates": candidates})

    def scan_new(self, known: set[str]) -> Scan:
        discovered: set[str] = set()
        candidates: list[int] = []
        settled = 0
        page_counts: list[int] = []
        for part in range(self.probe_pages):
            ids = self._listing(part)
            page_counts.append(len(ids))
            page_new = 0
            for item_id in ids:
                ident = f"muqbil:fatwa:{item_id}"
                discovered.add(ident)
                if ident not in known:
                    page_new += 1
                    candidates.append(item_id)
            settled = settled + 1 if page_new == 0 else 0
            if settled >= 2:
                break
        if len(candidates) > self.max_new:
            raise CollectionError(f"muqbil: {len(candidates)} new items exceed safe run limit {self.max_new}")
        records = [self._item(i) for i in candidates]
        # Do not acknowledge incomplete source entries.  They stay candidates on
        # the next run; other valid records are not published in a partial run.
        for rec in records:
            if len(re.sub(r"\s+", "", rec.body)) < 20:
                raise CollectionError(f"muqbil: listed fatwa has no published answer yet: {rec.identity}")
        return Scan(records, discovered, {"pages": len(page_counts), "page_sizes": page_counts, "new": len(records)})


class Hajuri(OfficialSource):
    key = "hajuri"
    source_hosts = ("sh-yahia.net",)
    audio_hosts = ("cdn.sh-yahia.net", "sh-yahia.net")
    source_info = {
        "id": key,
        "name": "الشيخ يحيى بن علي الحجوري حفظه الله",
        "kind": "official-site",
        "official_url": "https://sh-yahia.net/fatawa.php",
        "scope": "الفتاوى المكتوبة المنشورة في الموقع فقط؛ لا الكتب",
        "identity_scheme": "hajuri:fatwa:<official numeric id>",
    }
    max_new = 50

    def _listing(self, page_number: int) -> tuple[list[int], int]:
        suffix = "" if page_number == 1 else f"?page={page_number}"
        page = self.http.text("https://sh-yahia.net/fatawa.php" + suffix)
        ids = list(dict.fromkeys(int(x) for x in re.findall(r"show_fatawa_(\d+)\.html", page or "")))
        if not ids:
            raise CollectionError(f"hajuri: page {page_number} contains no expected fatwa links")
        pages = [int(x) for x in re.findall(r"fatawa\.php\?page=(\d+)", page or "")]
        return ids, max(pages or [1])

    def _all_ids(self) -> list[int]:
        first, last = self._listing(1)
        ids = list(first)
        for page_number in range(2, last + 1):
            got, reported_last = self._listing(page_number)
            if reported_last != last:
                raise CollectionError("hajuri: listing page count changed while scanning; retry later")
            ids += got
        return list(dict.fromkeys(ids))

    def _item(self, item_id: int) -> Fatwa:
        url = f"https://sh-yahia.net/show_fatawa_{item_id}.html"
        page = self.http.text(url)
        title_match = re.search(r"<h1[^>]*>(.*?)</h1>", page or "", re.S | re.I)
        title = clean_text(title_match.group(1)) if title_match else ""
        answer = clean_text(div_by_id(page or "", "fatawa-content"))
        answer = re.sub(r"^\s*(?:الجواب|الإجابة)\s*[:：]\s*", "", answer).strip()
        return Fatwa(
            identity=f"hajuri:fatwa:{item_id}", title=title, body=qa(title, answer), canonical_url=url,
        )

    def scan(self) -> Scan:
        ids = self._all_ids()
        return Scan([], {f"hajuri:fatwa:{x}" for x in ids}, {"listed": len(ids)})

    def scan_new(self, known: set[str]) -> Scan:
        ids = self._all_ids()
        unseen = [x for x in ids if f"hajuri:fatwa:{x}" not in known]
        if len(unseen) > self.max_new:
            raise CollectionError(f"hajuri: {len(unseen)} new items exceed safe run limit {self.max_new}")
        records = [self._item(x) for x in unseen]
        return Scan(records, {f"hajuri:fatwa:{x}" for x in ids}, {"listed": len(ids), "new": len(records)})


class Rabee(OfficialSource):
    key = "rabee"
    source_hosts = ("rabee.net",)
    audio_hosts = ("rabee.net",)
    source_info = {
        "id": key,
        "name": "الشيخ ربيع بن هادي المدخلي حفظه الله",
        "kind": "official-site-api",
        "official_url": "https://rabee.net/wp-json/wp/v2/alfatawi-api",
        "scope": "نوع الفتاوى الرسمي في واجهة الموقع فقط؛ لا الكتب",
        "identity_scheme": "rabee:fatwa:<official WordPress id>",
    }
    max_new = 50

    def _page(self, number: int) -> tuple[list[dict[str, Any]], int]:
        url = "https://rabee.net/wp-json/wp/v2/alfatawi-api?per_page=100&orderby=date&order=desc&page=" + str(number)
        # The API's total-pages response header is unavailable through the small
        # stdlib JSON helper, so obtain a JSON response body then infer the full
        # fixed historical range by walking until a short final page.
        data = self.http.json(url)
        if not isinstance(data, list) or not all(isinstance(x, dict) and isinstance(x.get("id"), int) for x in data):
            raise CollectionError(f"rabee: malformed official REST page {number}")
        if number == 1 and len(data) < 1:
            raise CollectionError("rabee: empty first REST page")
        return data, len(data)

    def _all_items(self) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        page = 1
        # WordPress maximum is 100 records/page.  A short final page is an
        # explicit complete-list sentinel; hitting this guard is a failure.
        while page <= 200:
            got, count = self._page(page)
            result += got
            if count < 100:
                return result
            page += 1
        raise CollectionError("rabee: REST pagination did not terminate")

    def _item(self, raw: dict[str, Any]) -> Fatwa:
        item_id = raw["id"]
        canonical = str(raw.get("link") or "")
        title = clean_text(str((raw.get("title") or {}).get("rendered") or ""))
        answer = clean_text(str((raw.get("content") or {}).get("rendered") or ""))
        answer = re.sub(r"^\s*(?:الجواب|الإجابة)\s*[:：]\s*", "", answer).strip()
        # The item title is the site's question text in this content type.
        return Fatwa(
            identity=f"rabee:fatwa:{item_id}", title=title, body=qa(title, answer), canonical_url=canonical,
            published=str(raw.get("date") or "")[:10],
        )

    def scan(self) -> Scan:
        items = self._all_items()
        return Scan([], {f"rabee:fatwa:{x['id']}" for x in items}, {"listed": len(items)})

    def scan_new(self, known: set[str]) -> Scan:
        items = self._all_items()
        unseen = [x for x in items if f"rabee:fatwa:{x['id']}" not in known]
        if len(unseen) > self.max_new:
            raise CollectionError(f"rabee: {len(unseen)} new items exceed safe run limit {self.max_new}")
        records = [self._item(x) for x in unseen]
        return Scan(records, {f"rabee:fatwa:{x['id']}" for x in items}, {"listed": len(items), "new": len(records)})


@dataclass(frozen=True)
class _AudioSection:
    id: str
    title: str
    children: int
    direct_items: int


class Othaimeen(OfficialSource):
    """Weekly full-scan of the official audio API's fatwa/meeting branch.

    The source has no trustworthy "changed since" endpoint.  A full, stable-ID
    scan once weekly is deliberate: it catches archive additions anywhere in the
    tree rather than assuming a page ordering that the official API does not
    promise.
    """
    key = "othaimeen"
    source_hosts = ("shekhapi.binothaimeen.net", "binothaimeen.net")
    audio_hosts = ("shekhcp.binothaimeen.net", "binothaimeen.net")
    cadence = "weekly"
    max_new = 50
    source_info = {
        "id": key,
        "name": "الشيخ محمد بن صالح العثيمين رحمه الله",
        "kind": "official-site-api",
        "official_url": "https://shekhapi.binothaimeen.net/course/sections/audio_library/100",
        "scope": "فرع «اللقاءات والفتاوى» الرسمي فقط؛ لا الكتب",
        "identity_scheme": "othaimeen:audio:<official UUID>",
        "cadence": "weekly-full-stable-id-scan",
    }

    api = "https://shekhapi.binothaimeen.net"
    content_host = "https://shekhcp.binothaimeen.net"

    @staticmethod
    def _ar(value: Any) -> str:
        return str(value.get("ar") or "").strip() if isinstance(value, dict) else ""

    def _json_pages(self, base: str) -> list[dict[str, Any]]:
        all_rows: list[dict[str, Any]] = []
        expected_last: int | None = None
        for page in range(1, 2001):
            sep = "&" if "?" in base else "?"
            raw = self.http.json(base + sep + f"page={page}")
            if not isinstance(raw, dict) or not isinstance(raw.get("data"), list) or not isinstance(raw.get("meta"), dict):
                raise CollectionError(f"othaimeen: malformed paginated response {base}")
            meta = raw["meta"]
            last = meta.get("last_page")
            current = meta.get("current_page")
            if not isinstance(last, int) or not isinstance(current, int) or current != page or last < page:
                raise CollectionError(f"othaimeen: invalid pagination metadata {base}: {meta}")
            if expected_last is None:
                expected_last = last
            elif expected_last != last:
                raise CollectionError(f"othaimeen: page count changed while scanning {base}")
            rows = raw["data"]
            if not all(isinstance(x, dict) and isinstance(x.get("id"), str) for x in rows):
                raise CollectionError(f"othaimeen: malformed data row from {base}")
            all_rows += rows
            if page == last:
                return all_rows
        raise CollectionError(f"othaimeen: pagination guard reached for {base}")

    def _tree(self) -> list[_AudioSection]:
        top = self.http.json(self.api + "/course/sections/audio_library/100")
        if not isinstance(top, dict) or not isinstance(top.get("data"), list):
            raise CollectionError("othaimeen: malformed top-level official API response")
        root = next((x for x in top["data"] if self._ar(x.get("title")) == "اللقاءات والفتاوى"), None)
        if not isinstance(root, dict) or not isinstance(root.get("id"), str):
            raise CollectionError("othaimeen: official fatwa/meetings branch was not found")
        work = [_AudioSection(str(root["id"]), "اللقاءات والفتاوى", int(root.get("children_count") or 0), int(root.get("many_lessons_count") or 0))]
        result: list[_AudioSection] = []
        seen: set[str] = set()
        # Breadth-first traversal makes a changed hierarchy detectable and keeps
        # API calls deterministic.  It never trusts a URL supplied by content.
        while work:
            current = work.pop(0)
            if current.id in seen:
                raise CollectionError(f"othaimeen: section cycle/duplicate {current.id}")
            seen.add(current.id)
            result.append(current)
            if current.children <= 0:
                continue
            child_rows = self._json_pages(self.api + f"/course/sections/audio_library/children/{current.id}?pageSize=100")
            for row in child_rows:
                try:
                    work.append(_AudioSection(str(row["id"]), self._ar(row.get("title")), int(row.get("children_count") or 0), int(row.get("many_lessons_count") or 0)))
                except (KeyError, TypeError, ValueError) as exc:
                    raise CollectionError(f"othaimeen: malformed audio section {row!r}") from exc
        return result

    def _audio_url(self, value: Any) -> str:
        raw = str(value or "").strip()
        if not raw:
            return ""
        if raw.startswith("https://"):
            return raw
        return self.content_host + quote(raw.replace("//", "/"), safe="/%:@")

    def _all_items(self) -> list[Fatwa]:
        sections = self._tree()
        if not sections:
            raise CollectionError("othaimeen: no official sections in the fatwa/meetings branch")

        def one(section: _AudioSection) -> list[Fatwa]:
            # `many_lessons_count` is useful UI metadata but can lag the actual
            # endpoint (the official API currently has such a mismatch).  Query
            # every discovered section, including a section that reports zero,
            # so a stale count can never hide a newly added item.
            rows = self._json_pages(self.api + f"/course/sections/audio_library/many_lessons/{section.id}/100")
            out: list[Fatwa] = []
            for raw in rows:
                obj = raw.get("objective") if isinstance(raw.get("objective"), dict) else {}
                title = self._ar(raw.get("title"))
                body = clean_text(self._ar(obj.get("content")))
                audio = self._audio_url(raw.get("certificate_url"))
                ident = f"othaimeen:audio:{raw['id']}"
                # API UUID is the durable identity; the root official site is
                # recorded as canonical provenance because this API has no
                # stable item-permalink endpoint.
                out.append(Fatwa(ident, title, body, "https://binothaimeen.net/", audio_url=audio))
            return out

        gathered: list[Fatwa] = []
        # Low concurrency is respectful and keeps an API failure fatal.
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(one, sec) for sec in sections]
            for future in as_completed(futures):
                gathered += future.result()
        ids = [x.identity for x in gathered]
        if len(ids) != len(set(ids)):
            raise CollectionError("othaimeen: duplicate official audio UUID in branch")
        return gathered

    def scan(self) -> Scan:
        records = self._all_items()
        return Scan(records, {x.identity for x in records}, {"listed": len(records), "sections": "full branch"})

    def scan_new(self, known: set[str]) -> Scan:
        all_records = self._all_items()
        unseen = [x for x in all_records if x.identity not in known]
        if len(unseen) > self.max_new:
            raise CollectionError(f"othaimeen: {len(unseen)} new items exceed safe run limit {self.max_new}")
        return Scan(unseen, {x.identity for x in all_records}, {"listed": len(all_records), "new": len(unseen), "sections": "full branch"})


SOURCES: dict[str, type[OfficialSource]] = {
    Muqbil.key: Muqbil,
    Hajuri.key: Hajuri,
    Rabee.key: Rabee,
    Othaimeen.key: Othaimeen,
}

# The two exclusions are intentional policy, not missing work:
# - Ibn Baz uses the deployed packs/binbaz/new/new-vN.json.gz mechanism, which
#   has a different app reader and is maintained by tools/bbnew.py.
# - al-Fawzan's current corpus is a historic mirror of a closed official site;
#   al-Albani is an archive portal whose current publication authority must be
#   documented before automatic ingestion is enabled.
EXCLUDED = {
    "binbaz": "Separate official incremental pack collector: tools/bbnew.py.",
    "fawzan": "No active official source confirmed; current corpus is an archive mirror.",
    "albani": "Archive portal is not enabled until publication authority is documented.",
}
