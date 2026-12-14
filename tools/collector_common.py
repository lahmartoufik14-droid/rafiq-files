#!/usr/bin/env python3
"""Small, stdlib-only primitives used by the official-fatwa collectors.

The collector deliberately makes no best-effort publication decision: an HTTP,
shape, parsing, or validation failure raises CollectionError.  The caller then
exits non-zero, so the GitHub Action never commits a partial result or advances
its state.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import gzip
import hashlib
import html
import json
import os
from pathlib import Path
import random
import re
import time
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, build_opener, HTTPRedirectHandler

USER_AGENT = "RafiqOfficialFatwas/1.0 (+dammajapp@gmail.com; non-commercial source attribution)"
STATE_SCHEMA = 2
NEWS_SCHEMA = 1
MAX_NEWS_ITEMS = 4000


class CollectionError(RuntimeError):
    """A source could not be read or validated safely."""


class RejectRedirects(HTTPRedirectHandler):
    """Do not silently follow a source to a third-party host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise CollectionError(f"unexpected redirect {code} for {req.full_url} -> {newurl}")


class Http:
    def __init__(self, allowed_hosts: Iterable[str], *, delay: float = 0.25, retries: int = 4):
        self.allowed_hosts = {h.lower() for h in allowed_hosts}
        self.delay = delay
        self.retries = retries
        self.opener = build_opener(RejectRedirects())

    def _allow(self, url: str) -> None:
        p = urlparse(url)
        if p.scheme != "https" or not p.hostname or p.hostname.lower() not in self.allowed_hosts:
            raise CollectionError(f"disallowed source URL: {url}")

    def bytes(self, url: str, *, missing_ok: bool = False) -> bytes | None:
        self._allow(url)
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                req = Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ar"})
                with self.opener.open(req, timeout=45) as response:
                    if response.status != 200:
                        raise CollectionError(f"unexpected HTTP {response.status} for {url}")
                    body = response.read()
                    if not body:
                        raise CollectionError(f"empty response for {url}")
                    time.sleep(self.delay)
                    return body
            except HTTPError as exc:
                if missing_ok and exc.code in (404, 410):
                    return None
                last = exc
            except (URLError, TimeoutError, OSError, CollectionError) as exc:
                last = exc
            if attempt + 1 < self.retries:
                # A short bounded backoff is polite to the source and deterministic enough for Actions.
                time.sleep((1.5 * (2 ** attempt)) + random.random() * 0.25)
        raise CollectionError(f"request failed after {self.retries} attempts: {url}: {last!r}")

    def text(self, url: str, *, missing_ok: bool = False) -> str | None:
        body = self.bytes(url, missing_ok=missing_ok)
        return body.decode("utf-8", "replace") if body is not None else None

    def json(self, url: str) -> Any:
        text = self.text(url)
        try:
            return json.loads(text or "")
        except json.JSONDecodeError as exc:
            raise CollectionError(f"invalid JSON from {url}: {exc}") from exc


def utcnow() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def today() -> str:
    return utcnow()[:10]


def host_is_allowed(url: str, hosts: Iterable[str]) -> bool:
    p = urlparse(url)
    return p.scheme == "https" and p.hostname is not None and p.hostname.lower() in {h.lower() for h in hosts}


def clean_text(raw: str) -> str:
    """Convert source HTML to readable, conservative plain text."""
    raw = re.sub(r"<(script|style|svg)\b[\s\S]*?</\1>", "", raw or "", flags=re.I)
    raw = re.sub(r"(?i)<br\s*/?>|</(?:p|div|li|h[1-6]|tr|blockquote|section)>", "\n", raw)
    raw = html.unescape(re.sub(r"<[^>]+>", "", raw)).replace("\xa0", " ").replace("\u200b", "")
    raw = re.sub(r"[ \t]+", " ", raw)
    raw = re.sub(r" *\n *", "\n", raw)
    raw = re.sub(r"\n{3,}", "\n\n", raw)
    return raw.strip()


def snippet(text: str, n: int = 150) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:n] + ("…" if len(text) > n else "")


def qa(question: str, answer: str) -> str:
    question, answer = question.strip(), answer.strip()
    if question and answer:
        return f"السؤال: {question}\nالجواب: {answer}"
    return answer or question


def div_by_id(html_text: str, element_id: str) -> str:
    """Return a div's inner HTML while correctly stepping over nested divs."""
    opening = re.search(rf"<div\b[^>]*\bid=[\"']{re.escape(element_id)}[\"'][^>]*>", html_text, re.I)
    if not opening:
        return ""
    depth = 1
    for tag in re.finditer(r"</?div\b[^>]*>", html_text[opening.end():], re.I):
        depth += -1 if tag.group(0).startswith("</") else 1
        if depth == 0:
            return html_text[opening.end():opening.end() + tag.start()]
    raise CollectionError(f"unclosed #{element_id} element")


def _atomic_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_bytes(content)
    os.replace(temp, path)


def atomic_json(path: Path, value: Any, *, pretty: bool = False) -> None:
    b = json.dumps(value, ensure_ascii=False, indent=2 if pretty else None,
                   separators=None if pretty else (",", ":"), sort_keys=False).encode("utf-8")
    _atomic_bytes(path, b + b"\n")


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CollectionError(f"cannot read JSON {path}: {exc}") from exc


def load_state(path: Path, source: str) -> dict[str, Any]:
    if not path.exists():
        return {"schema": STATE_SCHEMA, "source": source, "known": []}
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise CollectionError(f"cannot read state {path}: {exc}") from exc
    if data.get("schema") != STATE_SCHEMA or data.get("source") != source or not isinstance(data.get("known"), list):
        raise CollectionError(f"unexpected state schema for {source}: {path}")
    if len(data["known"]) != len(set(data["known"])):
        raise CollectionError(f"duplicate known identifiers in {path}")
    return data


def atomic_state(path: Path, value: dict[str, Any]) -> None:
    value = dict(value)
    value["schema"] = STATE_SCHEMA
    value["known"] = sorted(set(value.get("known", [])))
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    _atomic_bytes(path, gzip.compress(raw, compresslevel=9, mtime=0))


@dataclass(frozen=True)
class Fatwa:
    identity: str
    title: str
    body: str
    canonical_url: str
    published: str = ""
    audio_url: str = ""

    def validate(self, *, source_hosts: Iterable[str], audio_hosts: Iterable[str]) -> None:
        if not self.identity or len(self.identity) > 300:
            raise CollectionError("missing or implausible stable identity")
        if len(re.sub(r"\s+", "", self.title)) < 3:
            raise CollectionError(f"empty title for {self.identity}")
        if len(re.sub(r"\s+", "", self.body)) < 20:
            raise CollectionError(f"empty answer/body for {self.identity}")
        if not host_is_allowed(self.canonical_url, source_hosts):
            raise CollectionError(f"untrusted canonical URL for {self.identity}: {self.canonical_url}")
        if self.audio_url and not host_is_allowed(self.audio_url, audio_hosts):
            raise CollectionError(f"untrusted audio URL for {self.identity}: {self.audio_url}")


def news_payload(source: dict[str, Any], old: dict[str, Any], fresh: list[Fatwa]) -> dict[str, Any]:
    """Create the app's existing `news/<scholar>.json` v1 envelope.

    Index 5 is the stable ID consumed by the app's merger.  The envelope carries
    human-readable official-source provenance without requiring an app upgrade.
    """
    old_i = old.get("I", [])
    old_x = old.get("X", [])
    if not (isinstance(old_i, list) and isinstance(old_x, list) and len(old_i) == len(old_x)):
        raise CollectionError("existing news payload has invalid I/X arrays")
    seen = set()
    for row in old_i:
        if not isinstance(row, list) or len(row) < 6 or not isinstance(row[5], str):
            raise CollectionError("existing news payload contains invalid item")
        seen.add(row[5])
    rows: list[list[Any]] = []
    texts: list[str] = []
    for x in fresh:
        if x.identity in seen:
            continue
        seen.add(x.identity)
        answer_part = re.split(r"\n\s*(?:الجواب|ج)\s*[:：]\s*", x.body, maxsplit=1)[-1]
        rows.append(["f", x.title, -1, x.audio_url, -2, x.identity, snippet(answer_part), x.published or today()])
        texts.append(x.body)
    all_i, all_x = (rows + old_i)[:MAX_NEWS_ITEMS], (texts + old_x)[:MAX_NEWS_ITEMS]
    return {
        "v": NEWS_SCHEMA,
        "k": source["id"],
        "t": utcnow(),
        "n": len(all_i),
        "source": source,
        "I": all_i,
        "X": all_x,
    }


def payload_digest(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def display_url(url: str) -> str:
    """Stable official link usable in diagnostics, without unsafe unquoting."""
    p = urlparse(url)
    return p._replace(path=quote(p.path, safe="/%:@"), query=quote(p.query, safe="=&%:@?" )).geturl()
